"""Blocking work on Node's event loop that is not a codec (tree-sitter; nothing is imported or run): an `async` function
that runs, itself or through synchronous functions of the repository (top-level functions of the same file or of a file it
imports, `blocking_max_depth` calls down), a call that holds the one thread of the process:

  process   `child_process.execSync` / `execFileSync` / `spawnSync`     (the calls kind replays it; written in the async
            function itself it is already the calls kind's site)
  file      `fs.readFileSync` / `writeFileSync` / `appendFileSync` / `copyFileSync` through a helper
  tree      `fs.readdirSync` / `cpSync` / `rmSync` with `recursive: true`
  cpu       a parse-or-transform-everything call of a package, recognised by its import (HEAVY): no asynchronous form
            exists, so the fix is a worker thread

Not a site: a file of a worker thread (already off the loop), a start-up function, browser code, a call inside a nested
function (run elsewhere).
"""

from __future__ import annotations

import re
from pathlib import Path

from ...discover.base import is_test_path, read_text
from ..calls.extract import BROWSER_TREE, SERVER_FILE, STARTUP_NAMES, _ts_async, _ts_imports, _ts_name, _ts_resolve
from ..regex.extract import _line, _t, browser_path, parser, vendored
from .blocking import TEARDOWN
from .node_extract import FUNCTIONS, Helpers

PROCESS = {"execSync", "execFileSync", "spawnSync"}
FILE = {"readFileSync", "writeFileSync", "appendFileSync", "copyFileSync"}
TREE = {"readdirSync", "cpSync", "rmSync"}
# packages whose entry call parses, renders or optimises a whole document on the calling thread
HEAVY = {("svgo", "optimize"), ("papaparse", "parse"), ("csv-parse/sync", "parse"), ("csv-stringify/sync", "stringify"),
         ("xlsx", "read"), ("xlsx", "readFile"), ("xlsx", "write"), ("cheerio", "load"), ("node-html-parser", "parse"),
         ("jpeg-js", "decode"), ("jpeg-js", "encode")}
FAMILY_WORDS = {"process": "runs a child process and waits for it", "file": "reads or writes a file", "tree": "walks a directory tree",
                "cpu": "does CPU work in a library that has no asynchronous form"}
TRIGGER = re.compile(r"\basync\b")
ALL_FN = FUNCTIONS + ("method_definition", "generator_function_declaration")


def _own(fn):
    """The nodes of a function's body, not descending into nested functions or classes."""
    body = fn.child_by_field_name("body")
    stack = [body] if body is not None else []
    while stack:
        n = stack.pop()
        yield n
        for c in reversed(n.children):
            if c.type not in ALL_FN and c.type not in ("class_declaration", "class"):
                stack.append(c)


def _looped(n, fn) -> bool:
    p = n.parent
    while p is not None and p is not fn:
        if p.type in ("for_statement", "for_in_statement"):
            return True
        p = p.parent
    return False


def sinks(fn, imports) -> list[dict]:
    out = []
    for n in _own(fn):
        if n.type != "call_expression":
            continue
        ref = _ts_resolve(n.child_by_field_name("function"), imports)
        if ref is None:
            continue
        mod, name = ref[0].replace("node:", ""), ref[1]
        fam = ""
        if mod == "child_process" and name in PROCESS:
            fam = "process"
        elif mod in ("fs", "fs-extra") and name in FILE:
            fam = "file"
        elif mod in ("fs", "fs-extra") and name in TREE and re.search(r"recursive\s*:\s*true", _t(n)):
            fam = "tree"
        elif (mod, name) in HEAVY:
            fam = "cpu"
        if fam:
            out.append({"family": fam, "name": name if fam == "process" else f"{mod}.{name}", "line": _line(n), "looped": _looped(n, fn)})
    order = ("process", "cpu", "tree", "file")
    return sorted(out, key=lambda s: (order.index(s["family"]), s["line"]))


class Repo:
    def __init__(self, root: Path, depth: int = 3):
        self.root, self.depth = Path(root), depth
        self.hx = Helpers(self.root)
        self.files: dict = {}
        self._reach: dict = {}

    def file(self, rel: str):
        """(tree, imports, lines) of a file, or None."""
        if rel not in self.files:
            self.files[rel] = None
            src = read_text(self.root / rel)
            if src and not vendored(rel, src):
                tree = parser("tsx" if rel.endswith((".tsx", ".jsx", ".js", ".mjs", ".cjs")) else "ts").parse(src.encode())
                self.files[rel] = (tree, _ts_imports(tree), src.splitlines())
        return self.files[rel]

    def target(self, rel: str, call):
        callee = call.child_by_field_name("function")
        if callee is None or callee.type != "identifier":
            return None
        got = self.hx.find(rel, _t(callee))
        if not got or STARTUP_NAMES.search(_t(callee)):
            return None
        return got[0], got[1], _t(callee)

    def reach(self, rel: str, fn, name: str, depth: int) -> dict | None:
        key = (rel, name, depth)
        if key in self._reach:
            return self._reach[key]
        self._reach[key] = None
        f = self.file(rel)
        res = None
        if f is not None:
            got = sinks(fn, f[1])
            if got:
                res = {"sink": got[0], "file": rel, "path": []}
            elif depth > 1:
                for n in _own(fn):
                    t = self.target(rel, n) if n.type == "call_expression" else None
                    r = self.reach(t[0], t[1], t[2], depth - 1) if t else None
                    if r:
                        res = {**r, "path": [f"{t[2]} ({t[0]}:{t[1].start_point[0] + 1})"] + r["path"]}
                        break
        self._reach[key] = res
        return res


_MEMO: dict = {}


def ts_sites(root: Path, files: list[str], depth: int = 3) -> list[dict]:
    """Sites of both kinds: `kind` is `calls` for a child process reached through a helper, else `loop`."""
    key = (str(root), len(files), hash(tuple(files)), depth)
    if key in _MEMO:
        return _MEMO[key]
    repo = Repo(Path(root), depth)
    out: list[dict] = []
    for rel in files:
        if rel.endswith(".d.ts") or ".min." in rel or is_test_path(rel):
            continue
        src = read_text(Path(root) / rel)
        if not src or not TRIGGER.search(src):
            continue
        f = repo.file(rel)
        if f is None:
            continue
        tree, imports, lines = f
        browser = (browser_path(rel) or bool(re.match(r"\s*['\"]use client['\"]", src)) or bool(BROWSER_TREE.search(rel))) \
            and not SERVER_FILE.search(rel)
        if re.search(r"\bparentPort\b|\bworkerData\b", src) and "worker_threads" in src:
            continue
        groups: dict = {}
        stack = [tree.root_node]
        while stack:
            fn = stack.pop()
            stack.extend(reversed(fn.children))
            if fn.type not in ALL_FN or not _ts_async(fn):
                continue
            fname = _ts_name(fn) or (_t(fn.child_by_field_name("name")) if fn.child_by_field_name("name") is not None else "") or "an inline handler"
            aside = f"a start-up function ({fname})" if fname == "constructor" or STARTUP_NAMES.search(fname) else \
                f"a shut-down function ({fname})" if TEARDOWN.search(fname) else ""
            hits = [(s["line"], {"sink": s, "file": rel, "path": [], "target": None}, s["looped"])
                    for s in sinks(fn, imports) if s["family"] in ("cpu", "tree")]
            for n in _own(fn):
                t = repo.target(rel, n) if n.type == "call_expression" else None
                r = repo.reach(t[0], t[1], t[2], depth) if t else None
                if r:
                    hits.append((_line(n), {**r, "target": t}, _looped(n, fn)))
            for ln, hit, looped in sorted(hits, key=lambda h: h[0]):
                s, t = hit["sink"], hit["target"]
                gkey = (s["family"] == "process", (hit["file"], s["line"]) if t else ("", s["name"]), aside)     # one finding per file and blocking line
                if gkey in groups:
                    if all(a["line"] != ln for a in groups[gkey]["also"]) and groups[gkey]["line"] != ln:
                        groups[gkey]["also"].append({"line": ln, "function": fname, "code": lines[ln - 1].strip()[:160] if 0 < ln <= len(lines) else ""})
                    continue
                code = lines[ln - 1].strip()[:160] if 0 < ln <= len(lines) else ""
                sf = repo.file(hit["file"])
                scode = sf[2][s["line"] - 1].strip()[:160] if sf and 0 < s["line"] <= len(sf[2]) else ""
                site = {"file": rel, "line": ln, "end_line": ln, "language": "typescript", "runtime": "node", "symbol": fname, "function": fname,
                        "kind": "calls" if s["family"] == "process" else "loop", "scenario": "loop_blocking", "family": s["family"],
                        "call": s["name"], "code": code, "text": f"loop_blocking:{s['name']}:{code}", "in_async": True, "in_function": True,
                        "browser": browser, "aside": aside, "in_loop": bool(looped or s.get("looped")),
                        "through": {"name": t[2], "file": t[0], "line": t[1].start_point[0] + 1, "at": t[1].start_point[0] + 1,
                                    "via": "a function of the repository", "twin": ""} if t else None,
                        "path": hit["path"][:6], "sink": {"name": s["name"], "file": hit["file"], "line": s["line"], "code": scode, "note": ""},
                        "idiom": "", "also": []}
                groups[gkey] = site
                out.append(site)
    _MEMO.clear()
    _MEMO[key] = out
    return out


def fix_words(s: dict) -> str:
    fam = s.get("family")
    name = (s.get("sink") or {}).get("name") or "the call"
    if fam == "process":
        return "await util.promisify(child_process.execFile)(...), or spawn with the same timeout: the loop keeps serving while the child runs"
    if fam == "cpu":
        return f"run {name}() in a worker thread (node:worker_threads; one per job with a timeout, or a pool made once)"
    return f"await the asynchronous form (fs.promises.{name.split('.')[-1].replace('Sync', '')})"


def evidence_words(s: dict) -> str:
    sk, t = s.get("sink") or {}, s.get("through") or {}
    at = f"{sk.get('name')} at {sk.get('file')}:{sk.get('line')}"
    if not t:
        return at
    return " -> ".join([f"{t.get('name')}() ({t.get('file')}:{t.get('line')})"] + list(s.get("path") or []) + [at])


__all__ = ["ts_sites", "fix_words", "evidence_words", "FAMILY_WORDS"]
