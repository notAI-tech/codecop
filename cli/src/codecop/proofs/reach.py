"""Statements a change reaches through a call it adds: the statement's own lines did not change, its path did.

A changed function that now calls a repository method, a generated query function or a service that runs a statement
has to prove that statement on the new path. Two steps around the one discover call of items.py:

  find   before discover: the call graph (discover/origins.build, the same one a scan links callers with) of the
         changed files and the files that resolve them; each call on an added line of a changed function that the
         change adds (the name occurs more often in the file than in the base's, or its loop is new) is resolved and
         followed down `[prove] reach_hops` calls. The files of the functions reached, and the files those import, are
         added to what discover reads (the graph is built again, at most `reach_hops` times).
  rows   after discover: one row per statement that sits in a function reached.
           query   where = the new call site; the statement's own place is in detail.reached. It must show
                   "reads no more than it needs": the unchanged statement measured as it is (run.py, the sandbox's
                   rules and index advisor), Nothing to gain = Shown, a cheaper form with the same rows = Problem
                   found, a trade-off stays a trade-off. "same rows" is not asked: the statement did not change.
           loop    when the added call sits inside a loop of the changed function: one row per loop (where = the loop),
                   each statement reached named in detail. A function reached that writes through an ORM session
                   (`session.flush()`, `.commit()`, `.save()`) with no statement of its own listed counts as per-item
                   work here; outside a loop it has nothing to measure and is counted, not listed.
         A statement whose own lines changed already has its row and is left out here.

What it cannot follow is counted with the reason (coverage.reached.not_resolved): a call whose receiver's type is not
known, a call with too many possible implementations, a name imported from a file that is not in the checkout.
A call the change only moved or re-indented is not a new call. Calls passed as values (`xs.map(fetch_one)`) are not
followed.
"""

from __future__ import annotations

import os
import re
import time
from collections import deque
from pathlib import Path

from . import change as CH

QUERY_REACHED = ["reads no more than it needs"]
WHY_TYPE = "receiver type not known (dynamic dispatch)"
WHY_MANY = "too many possible implementations (dynamic dispatch)"
WHY_FILE = "defined in a file not in the checkout (generated code not found)"
# a write sent by an ORM's unit of work: the statement is built by the library when this runs, so no text is read
SESSION_WRITE = re.compile(r"\b[\w.]*(?:session|sess|db|em|uow|tx|conn|manager)\w*\.(?:flush|commit)\(\s*\)", re.I)
UNIT_WRITE = re.compile(r"\.(?:flush|commit|save_changes|SaveChanges(?:Async)?)\(\s*\)|\.(?:save|saveAll|saveAndFlush|persist)\(|\.save!")
NOT_CODE = re.compile(r"\.(css|scss|sass|less|svg|png|jpe?g|gif|webp|json|md|mdx|graphql|gql|html|txt|ya?ml|woff2?)$", re.I)
TS_IMPORT = re.compile(r"""(?m)^\s*import\s+(?:type\s+)?([^'";]+?)\s+from\s+['"]([^'"]+)['"]""")
PY_FROM = re.compile(r"(?m)^\s*from\s+([.\w]+)\s+import\s+(?:\(([\w\s,]+)\)|([\w \t,]+))")
GO_IMPORT = re.compile(r'(?m)^\s*(?:import\s+)?(?:([\w.]+)\s+)?"([\w./~-]+/[\w./~-]+)"\s*$')


def _norm(text: str) -> str:
    return " ".join(str(text).split())


# The call graphs of one listing run, by exactly what they were built from: the root, the files in order, each file's size
# and change time. A reader that asks for the graph of the same files in the same run gets the one already built. It is
# emptied when the listing ends (graphs_scope): nothing is kept across runs (a parsed-tree cache was measured at hundreds
# of MB and ruled out).
_GRAPHS: dict | None = None


class graphs_scope:
    """`with graphs_scope():` one listing run; graphs of identical file sets are built once inside it."""

    def __enter__(self):
        global _GRAPHS
        self.outer = _GRAPHS
        if _GRAPHS is None:
            _GRAPHS = {}
        return self

    def __exit__(self, *exc):
        global _GRAPHS
        _GRAPHS = self.outer
        return False


def _graph_key(root: Path, files: list[str]):
    out = []
    for f in files:
        try:
            st = os.stat(os.path.join(root, f))
            out.append((f, st.st_size, st.st_mtime_ns))
        except OSError:
            out.append((f, -1, -1))
    return (str(root), tuple(out))


def _graph(root: Path, files: list[str]):
    """(index, languages, entries, callers) of `files` with every function's call list kept; None when it cannot be built."""
    from ..discover import LANG_BY_EXT, origins
    key = _graph_key(root, files) if _GRAPHS is not None else None
    if key is not None and key in _GRAPHS:
        return _GRAPHS[key]
    by_lang: dict[str, list[str]] = {}
    for f in files:
        lang = LANG_BY_EXT.get(os.path.splitext(f)[1])
        if lang:
            by_lang.setdefault(lang, []).append(f)
    keep = origins.KEEP_CALLS
    origins.KEEP_CALLS = True
    try:
        g = origins.build(root, by_lang, origins.load_entry_rules())
    except Exception:       # noqa: BLE001 -- no grammar, or a parse the graph cannot survive: said in the notes
        g = None
    finally:
        origins.KEEP_CALLS = keep
    if key is not None:
        _GRAPHS[key] = g
    return g


class _Loops:
    """The loops of the changed files (discover/loops' scan and description), asked per call line."""

    def __init__(self, root: Path, g):
        from ..discover import loops
        ix, langs, entries, callers = g
        self.t = loops.Tracker(root, ix, langs, callers, entries, [], {"loops": 0})
        self.t._known = set()
        self.src: dict[str, bytes] = {}

    def at(self, rel: str, line: int, name: str, top) -> dict | None:
        """The innermost loop of `rel` that repeats the call of `name` on `line`, inside the function `top`."""
        t = self.t
        try:
            if rel not in t.file_loops:
                t._scan(rel)
            found = t.file_loops.get(rel) or []
            if not found:
                return None
            src = self.src.get(rel)
            if src is None:
                src = self.src[rel] = t._read(rel) or b""
            start = t._line_byte(rel, line)
            text = src[start:src.find(b"\n", start) if src.find(b"\n", start) >= 0 else len(src)]
            col = text.find(name.encode("utf-8", "replace"))
            pos = start + (col if col >= 0 else len(text) - len(text.lstrip()))
            for i in t._holding(found, pos):
                lp = found[i]
                if top is not None and not top.module and not (top.sb <= lp.sb and lp.eb <= top.eb):
                    continue
                info = t.loop_info(rel, i)
                return {k: v for k, v in info.items() if not k.startswith("_")}
        except Exception:       # noqa: BLE001 -- a loop the reader cannot follow: the call is listed as outside a loop
            return None
        return None


def _unread(root: Path, path: str, text: str, tracked: list[str], cache: dict) -> set[str]:
    """The names a file imports from the repository's own modules that are not in the checkout."""
    if "stems" not in cache:
        stems: set[str] = set()
        for p in tracked:
            stem = re.sub(r"/(index|__init__|mod)$", "", os.path.splitext(p)[0])
            parts = stem.split("/")
            stems.update((parts[-1], "/".join(parts[-2:])))
        cache["stems"] = stems
        cache["tops"] = {p.split("/")[0] for p in tracked if "/" in p} | {p.split("/")[1] for p in tracked if p.count("/") > 1 and p.startswith(("src/", "lib/", "app/"))}
        cache["go_dirs"] = {os.path.dirname(p) for p in tracked if p.endswith(".go")}
        mod = ""
        try:
            m = re.search(r"(?m)^module\s+(\S+)", (root / "go.mod").read_text(errors="replace"))
            mod = m.group(1) if m else ""
        except OSError:
            pass
        cache["go_mod"] = mod
    stems = cache["stems"]
    out: set[str] = set()

    def missing(parts: list[str]) -> bool:
        parts = [x for x in parts if x and x not in (".", "..", "@", "~")]
        if not parts:
            return False
        return ("/".join(parts[-2:]) if len(parts) > 1 else parts[-1]) not in stems and parts[-1] not in stems

    if path.endswith(".py"):
        for m in PY_FROM.finditer(text):
            mod, names = m.group(1), m.group(2) or m.group(3) or ""
            parts = [x for x in mod.split(".") if x]
            if not (mod.startswith(".") or (parts and parts[0] in cache["tops"])) or not parts:
                continue
            if missing(parts):
                out.update(n.split(" as ")[-1].strip() for n in names.split(",") if n.strip())
    elif path.endswith(".go"):
        mod = cache["go_mod"]
        for m in GO_IMPORT.finditer(text):
            alias, imp = m.group(1), m.group(2)
            if mod and imp.startswith(mod + "/") and imp[len(mod) + 1:] not in cache["go_dirs"]:
                out.add(alias if alias and alias not in (".", "_") else imp.rsplit("/", 1)[-1])
    else:
        for m in TS_IMPORT.finditer(text):
            names, spec = m.group(1), m.group(2)
            if not spec.startswith((".", "@/", "~/")) or NOT_CODE.search(spec):
                continue
            if missing(re.sub(r"\.(js|jsx|ts|tsx|mjs|cjs)$", "", spec).split("/")):
                for n in re.split(r"[,{}]", names):
                    n = n.strip().split(" as ")[-1].strip()
                    if n and n != "*":
                        out.add(n.replace("* as ", "").strip())
    return out


def _resolve(g, fn, call, memo: dict) -> list:
    ix, langs = g[0], g[1]
    key = (fn.id, call[0], call[1], call[2], call[4])
    got = memo.get(key)
    if got is None:
        lang = langs.get(fn.lang)
        try:
            found = lang.resolve(fn, call) if lang is not None else []
        except Exception:       # noqa: BLE001
            found = []
        seen: set[int] = set()
        got = memo[key] = [t for t in found if t.id != fn.id and not t.abstract and not t.module and not (t.id in seen or seen.add(t.id))]
    return got


def _top(fn):
    """The function a person would name for a call: the one around an inline closure."""
    while fn.inline and fn.lex is not None and not fn.lex.module:
        fn = fn.lex
    return fn


def _count(text: str, name: str) -> int:
    return len(re.findall(rf"(?<![\w$]){re.escape(name)}(?![\w$])", text))


def _new_calls(root: Path, change: dict, by_path: dict, changed: list[str], g, tracked: list[str], st: dict, doc: dict, memo: dict) -> list[dict]:
    """The calls the change adds in its changed functions, each with the functions it resolves to."""
    ix, langs = g[0], g[1]
    loops = _Loops(root, g)
    cache: dict = {}
    calls: list[dict] = []
    not_resolved: dict[str, int] = {}
    examples: dict[str, list[str]] = {}
    cap = int(st["reach_max_targets"])
    out_replaced = [0]
    for path in changed:
        f = by_path[path]
        fns = [fn for fn in ix.by_file.get(path, ()) if fn.calls]
        if not fns or not f.get("lines"):
            continue
        try:
            head = (root / path).read_text(errors="replace")
        except OSError:
            continue
        base = CH.base_text(root, change, f)
        head_lines = head.splitlines()
        edits: dict = {}
        unread: set[str] | None = None
        for fn in fns:
            top = _top(fn)
            for call in fn.calls:
                kind, name, qual, line, _nargs = call
                if kind != "c" or not name or not CH.touched(f, line, line):
                    continue
                lp = loops.at(path, line, name, top)
                new_loop = False
                if lp and CH.touched(f, int(lp.get("line") or 0), int(lp.get("line") or 0)) and lp.get("form") != "callback":
                    header = _norm(head_lines[int(lp["line"]) - 1]) if 0 < int(lp.get("line") or 0) <= len(head_lines) else ""
                    new_loop = base is None or (bool(header) and header not in {_norm(x) for x in base.splitlines()})
                if base is not None and not new_loop and _count(head, name) <= _count(base, name):
                    continue        # the call was there: its line moved or was re-indented
                if base is not None and not new_loop and _replaced(f, line, head_lines, base, name, edits):
                    out_replaced[0] += 1
                    continue        # a call the base made at this place under another name or with other arguments
                targets = [t for t in _resolve(g, fn, call, memo) if not t.test]
                why = ""
                if not targets:
                    if unread is None:
                        unread = _unread(root, path, head, tracked, cache)
                    first = re.sub(r"^(self|this|cls)\.", "", qual or "").split(".")[0].lstrip("_")
                    lang = langs.get(fn.lang)
                    named = [c for c in (getattr(lang, "by_name", {}).get(name) or ()) if not c.test and c.method == bool(qual)]
                    if name in unread or (first and first in unread):
                        why = WHY_FILE
                    elif named and name not in ix.ambiguous and len(name) >= 4:
                        why = WHY_TYPE
                elif len(targets) > cap:
                    why, targets = WHY_MANY, []
                if why:
                    not_resolved[why] = not_resolved.get(why, 0) + 1
                    examples.setdefault(why, []).append(f"{(qual + '.') if qual else ''}{name} at {path}:{line}")
                    # the files of the functions it may be: rows() says "the database" only when one of them holds a statement
                    doc.setdefault("unfollowed", []).append({"why": why, "files": sorted({c.file for c in named}) if why == WHY_TYPE else []})
                if targets:
                    calls.append({"file": path, "line": line, "name": name, "qual": qual, "fn": top, "targets": targets, "loop": lp, "new_loop": new_loop})
    doc["not_resolved"], doc["examples"] = not_resolved, examples
    doc["replaced"] = out_replaced[0]
    return calls


_CALL_AT = re.compile(r"([A-Za-z_$][\w$]*)\s*(?:<[^<>()]*>)?\s*\(")


def _replaced(f: dict, line: int, head_lines: list[str], base: str, name: str, memo: dict) -> bool:
    """Whether the call of `name` on `line` replaces a call the base made at the same place: the lines the change replaced
    there (the paired block of a line diff) hold a call with the same text before it (`ctx.` in `ctx.ServerError(` ->
    `ctx.APIErrorInternal(`, `x, err := ` before another helper). A rename, a changed argument or a call moved into a
    wrapper is not a new path to what it reaches."""
    import difflib
    if "pairs" not in memo:
        old = base.splitlines()
        pairs: dict[int, tuple[int, int]] = {}
        sm = difflib.SequenceMatcher(None, [_norm(x) for x in old], [_norm(x) for x in head_lines], autojunk=False)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "replace":
                for j in range(j1, j2):
                    pairs[j + 1] = (i1, i2)
        memo["pairs"], memo["old"] = pairs, old
    got = memo["pairs"].get(line)
    if got is None or not 0 < line <= len(head_lines):
        return False
    text = head_lines[line - 1]
    m = next((m for m in _CALL_AT.finditer(text) if m.group(1) == name), None)
    if m is None:
        return False
    before = _norm(text[:m.start(1)])
    for t in memo["old"][max(got[0] - 2, 0):got[1] + 2]:
        for o in _CALL_AT.finditer(t):
            if _norm(t[:o.start(1)]) != before or o.group(1) in SMALL_CALLS:
                continue
            # nothing before the call: only a rename (the same arguments) counts
            if before or _norm(t[o.end():]) == _norm(text[m.end():]):
                return True
    return False


SMALL_CALLS = {"if", "for", "while", "switch", "return", "func", "function", "def", "fn", "print", "len", "make", "append"}


def _walk(g, call: dict, hops: int, cap: int, kids: dict, memo: dict) -> None:
    """call['reached'] = {function id: (hops, the function id it was reached from)}: breadth first, `hops` calls down."""
    reached: dict[int, tuple[int, int | None]] = {t.id: (1, None) for t in call["targets"]}
    todo = deque(call["targets"])
    own = call["fn"].id
    while todo:
        t = todo.popleft()
        d = reached[t.id][0]
        if d >= hops:
            continue
        body, stack = [t], list(kids.get(t.id, ()))
        while stack:
            k = stack.pop()
            body.append(k)
            stack.extend(kids.get(k.id, ()))
        for u in body:
            for c in u.calls:
                if c[0] != "c":
                    continue
                got = _resolve(g, u, c, memo)
                if len(got) > cap:
                    continue
                for n in got:
                    if n.id not in reached and n.id != own and not n.test:
                        reached[n.id] = (d + 1, t.id)
                        todo.append(n)
    call["reached"] = reached


def find(root: Path, change: dict, by_path: dict, tracked: list[str], src: list[str], extra: list[str], st: dict) -> dict:
    """{calls, files: more files for discover to read, graph, not_resolved: {reason: n}, examples, seconds, stopped?}."""
    from . import items as IT
    t0 = time.monotonic()
    doc: dict = {"calls": [], "files": [], "graph": None, "not_resolved": {}, "examples": {}, "seconds": 0.0}
    hops = int(st["reach_hops"])
    changed = [p for p in src if not IT.is_test(p)]
    if hops < 1 or not changed:
        return doc
    have = list(dict.fromkeys(src + extra))
    known = set(have)
    imported = set(src)         # the files whose imports are already among `have`
    room = max(int(st["max_resolve_files"]) - len(extra), 0)
    only_imports = {**st, "schema_globs": [], "resolve_siblings": False}
    for _round in range(hops):
        g = _graph(root, have)
        if g is None:
            doc["stopped"] = "the call graph of the changed files could not be built"
            break
        memo: dict = {}
        calls = _new_calls(root, change, by_path, changed, g, tracked, st, doc, memo)
        doc["graph"], doc["calls"] = g, calls
        if not calls:
            break
        kids: dict[int, list] = {}
        for fn in g[0].fns:
            if fn.lex is not None and not fn.lex.module and (fn.inline or not fn.container):
                kids.setdefault(fn.lex.id, []).append(fn)
        for c in calls:
            _walk(g, c, hops, int(st["reach_max_targets"]), kids, memo)
        fns = g[0].fns
        frontier = sorted({fns[fid].file for c in calls for fid, (d, _p) in c["reached"].items() if d < hops} - imported)
        if not frontier or not room:
            break
        imported.update(frontier)
        more = [p for p in IT._resolve_files(root, tracked, frontier, only_imports) if p not in known][:room]
        if not more:
            break
        room -= len(more)
        have += more
        known.update(more)
        doc["files"] += more
    doc["seconds"] = round(time.monotonic() - t0, 2)
    return doc


def _path(g, call: dict, fid: int) -> list[str]:
    fns, out = g[0].fns, []
    cur: int | None = fid
    while cur is not None and len(out) < 12:
        out.append(fns[cur].symbol or fns[cur].name)
        cur = call["reached"][cur][1]
    return out[::-1]


def _sizes(root: Path) -> dict:
    """Stated table sizes (short name -> rows), to put reads of large tables first; {} when none are stated."""
    try:
        from .. import statedsizes
        return {k: int(v[0]) for k, v in statedsizes.load(root, None, None).items()}
    except Exception:       # noqa: BLE001 -- no sizes: the order is by hops and kind
        return {}


def rows(root: Path, doc: dict, inv: dict, by_path: dict, items: list[dict], notes: list[str], ctx: dict, used: set, st: dict) -> None:
    """The rows of the statements reached, appended to `items`; the counts in ctx['reach'] (coverage reads them)."""
    from . import items as IT
    g = doc.get("graph")
    out = ctx["reach"] = {"calls": len(doc.get("calls") or []), "rows": 0, "queries": 0, "loops": 0, "not_resolved": dict(doc.get("not_resolved") or {}),
                          "writes_not_listed": 0, "over_limit": 0, "more_files": len(doc.get("files") or []), "seconds": doc.get("seconds") or 0.0}
    if doc.get("stopped"):
        notes.append(f"new calls of unchanged statements not followed: {doc['stopped']}")
    for why, n in out["not_resolved"].items():
        ex = (doc.get("examples") or {}).get(why) or []
        notes.append(f"{n} new call{'s' if n != 1 else ''} not followed: {why}: " + ", ".join(ex[:4]) + (f" and {len(ex) - 4} more" if len(ex) > 4 else ""))
    db_files = {s.get("file") or "" for s in inv.get("call_sites") or [] if not s.get("is_test") and s.get("kind") != "sql_file"}
    # a call not followed whose possible targets sit in a file that holds a statement may reach the database
    out["not_resolved_db"] = sum(1 for u in doc.get("unfollowed") or [] if set(u.get("files") or ()) & db_files)
    if g is None or not doc.get("calls"):
        return
    ix = g[0]
    by_fn: dict[int, list[dict]] = {}
    for s in inv.get("call_sites") or []:
        if s.get("is_test") or s.get("kind") == "sql_file":
            continue
        if s.get("statement") != "select" and s.get("statement") not in IT.WRITES:
            continue
        fn = ix.at_line(s.get("file") or "", int(s.get("line") or 0))
        while fn is not None and not fn.module:
            by_fn.setdefault(fn.id, []).append(s)
            fn = fn.lex
    listed = {id(v["site"]) for v in ctx["sites"].values() if v.get("site")}
    cap = int(st["max_reached_items"])
    texts: dict[str, list[str]] = {}

    def body(fn) -> str:
        if fn.file not in texts:
            try:
                texts[fn.file] = (root / fn.file).read_text(errors="replace").splitlines()
            except OSError:
                texts[fn.file] = []
        return "\n".join(texts[fn.file][max(fn.start - 1, 0):fn.end])

    seen_q: dict[tuple, int] = {}
    order: dict[tuple, int] = {}
    pending: list[dict] = []
    done: set[tuple] = set()
    loops: dict[tuple, dict] = {}       # (file, loop line) -> {"lp", "fn", "members": [...]}
    for call in sorted(doc["calls"], key=lambda c: (c["file"], c["line"])):
        caller = call["fn"]
        sym = "" if caller.module else (caller.symbol or caller.name)
        found: list[tuple] = []     # (site or None, function, hops)
        for fid, (d, _p) in sorted(call["reached"].items(), key=lambda kv: (kv[1][0], kv[0])):
            fn = ix.fns[fid]
            ss = [s for s in by_fn.get(fid, ()) if id(s) not in listed
                  and not (s.get("file") in by_path and CH.touched(by_path[s["file"]], int(s.get("line") or 0), int(s.get("end_line") or s.get("line") or 0)))]
            for s in ss:
                found.append((s, fn, d))
            if not any(s.get("statement") in IT.WRITES for s in by_fn.get(fid, ())):
                text = body(fn)
                if SESSION_WRITE.search(text) or (fn.file in db_files and UNIT_WRITE.search(text)):
                    found.append((None, fn, d))
        if not found:
            continue
        lp = call.get("loop")
        if lp:
            slot = loops.setdefault((call["file"], int(lp.get("line") or 0)), {"lp": lp, "fn": caller, "sym": sym, "members": [], "calls": [], "new": call["new_loop"]})
            slot["calls"].append(f"{call['file']}:{call['line']}")
            for s, fn, d in found:
                key = (s.get("id") if s else None, fn.id)
                if key not in {(m[0].get("id") if m[0] else None, m[1].id) for m in slot["members"]}:
                    slot["members"].append((s, fn, d, call))
            continue
        for s, fn, d in found:
            if s is None:
                out["writes_not_listed"] += 1
                continue
            key = (call["file"], sym, s.get("file"), s.get("symbol") or "", s.get("sql_hash") or IT.sha(s.get("sql") or "")[:12])
            if key in done:
                continue
            done.add(key)
            if out["rows"] + len(pending) >= cap:
                out["over_limit"] += 1
                continue
            place = (call["file"], sym, s.get("file"), s.get("symbol") or "")
            order[place] = order.get(place, 0) + 1
            seen_q[key] = seen_q.get(key, 0) + 1
            iid = IT.item_id("query", "reached", *key, seen_q[key])
            text = _norm(s.get("sql") or "")
            kind = s.get("statement") or ""
            callee = fn.symbol or fn.name
            pending.append({"id": iid, "slot": IT.sha("reached", *place, order[place])[:16], "kind": "query", "file": call["file"], "line": int(call["line"]),
                          "where": f"{call['file']}:{call['line']}", "symbol": sym,
                          "what": f"{sym or os.path.basename(call['file'])}: a new call reaches {IT._sql_name({**s, 'symbol': callee})} ({s.get('file')}:{s.get('line')})",
                          "change": "new call", "must_show": list(QUERY_REACHED) if kind == "select" else IT.query_states(kind),
                          "fingerprint": IT.sha("reached", _norm(body(caller)), s.get("engine") or "", text)[:16],
                          "detail": {"statement": kind, "engine": s.get("engine") or "", "tables": list(s.get("tables") or []), "sql": text[:400],
                                     "reached": {"statement_at": f"{s.get('file')}:{s.get('line')}", "function": callee, "hops": d,
                                                 "through": _path(g, call, fn.id), "call": f"{(call['qual'] + '.') if call['qual'] else ''}{call['name']}",
                                                 **({"implementations": len(call["targets"])} if len(call["targets"]) > 1 else {})}}})
            pending[-1]["_site"], pending[-1]["_hops"] = s, d
    # query rows listed: the most relevant first (the statement fewest calls from the new call, reads before writes, the
    # largest stated table first), at most [prove] reached_queries_shown unless every row is asked for (--all); the rest
    # are a count (coverage, notes)
    # A statement the change did not write, reached through a new call outside a loop, runs once more per call: listed
    # only when the changed function itself calls the function that reads (one call down, a read of a table: is this
    # read needed here? a read by id too), or when the calling function is marked hot ([heat.entries]); at most
    # [prove] reached_queries_shown; every one with --all. Reads deeper behind a helper and writes are a
    # count (coverage, notes). A new call inside a loop is a loop row (below).
    hot = set(ctx.get("hot") or ())
    every = bool(st.get("list_other_code"))
    shown_max = len(pending) if every else int(st.get("reached_queries_shown", 3))
    sizes = _sizes(root) if len(pending) > shown_max else {}
    pending.sort(key=lambda it: (f"{it['file']}:{it['symbol']}" not in hot, it["_hops"], it["detail"]["statement"] != "select",
                                 -max([sizes.get(str(t).split(".")[-1].lower(), 0) for t in it["detail"]["tables"]] or [0]), it["file"], it["line"]))
    for k, it in enumerate(pending):
        s = it.pop("_site")
        it.pop("_hops")
        if f"{it['file']}:{it['symbol']}" in hot and not every:
            it["why_listed"] = "the calling function is marked hot in codecop.toml [heat.entries]"
        elif k >= shown_max or (not every and (it["detail"]["reached"]["hops"] != 1 or it["detail"]["statement"] != "select"
                                                or not IT.NO_TABLE.search(s.get("sql") or ""))):
            out["not_listed"] = out.get("not_listed", 0) + 1
            continue
        items.append(it)
        ctx["sites"][it["id"]] = {"site": s, "was": None, "reached": True}
        used.add((it["file"], int(it["line"])))
        out["rows"] += 1
        out["queries"] += 1
    at = {(it["file"], it["line"]): it for it in items if it["kind"] == "loop"}
    seen_l: dict[tuple, int] = {}
    for (file, line), slot in sorted(loops.items()):
        lp, caller, sym = slot["lp"], slot["fn"], slot["sym"]
        members = slot["members"]
        places = [f"{s.get('file')}:{s.get('line')}" if s else f"{fn.file}:{fn.start}" for s, fn, _d, _c in members]
        reached = [{"statement_at": places[i], "function": fn.symbol or fn.name, "hops": d, "call_at": f"{c['file']}:{c['line']}",
                    "statement": (s.get("statement") or "") if s else "a write through the ORM session"} for i, (s, fn, d, c) in enumerate(members)]
        for _s, _fn, _d, c in members:
            used.add((c["file"], int(c["line"])))
        have = at.get((file, line))
        if have is not None:        # the loop is already a row (its statements were tied to it by discover): the new calls are named on it
            have["detail"]["reached"] = reached
            continue
        if out["rows"] >= cap:
            out["over_limit"] += 1
            continue
        key = (file, lp.get("function") or sym, lp.get("over") or lp.get("form") or "")
        seen_l[key] = seen_l.get(key, 0) + 1
        iid = IT.item_id("loop", "reached", *key, seen_l[key])
        tables = sorted({str(t).split(".")[-1] for s, _f, _d, _c in members if s for t in s.get("tables") or []})
        names = list(dict.fromkeys(fn.symbol or fn.name for _s, fn, _d, _c in members))
        over = f" of {lp['over']}" if lp.get("over") else ""
        doing = f"a statement on {', '.join(tables[:3])}" if tables else "a write through the ORM session"
        items.append({"id": iid, "slot": IT.sha("loop", "reached", *key, seen_l[key])[:16], "kind": "loop", "file": file, "line": line,
                      "where": f"{file}:{line}", "symbol": lp.get("function") or sym,
                      "what": f"{lp.get('function') or sym or 'loop'}: a new call runs {', '.join(names[:3])} ({doing}) per item{over}",
                      "change": "new loop" if slot["new"] else "new call in a loop", "must_show": list(IT.LOOP),
                      "fingerprint": IT.sha("loop", "reached", _norm(body(caller)),
                                            *sorted((s.get("sql_hash") or _norm(s.get("sql") or "")) if s else _norm(body(fn)) for s, fn, _d, _c in members))[:16],
                      "detail": {"pattern": "reached", "label": "", "engine": next((s.get("engine") or "" for s, _f, _d, _c in members if s), ""),
                                 "statements": places[:6], "tables": tables, "over": lp.get("over") or "", "reached": reached}})
        ctx["sites"][iid] = {"pattern": {"kind": "reached", "loops": [dict(lp)], "driver": {},
                                         "members": [{"site_id": s.get("id"), "file": s.get("file"), "line": s.get("line"), "tables": s.get("tables") or []}
                                                     for s, _f, _d, _c in members if s]}, "reached": True}
        used.add((file, line))
        out["rows"] += 1
        out["loops"] += 1
    if out["writes_not_listed"]:
        n = out["writes_not_listed"]
        notes.append(f"{n} new call{'s' if n != 1 else ''} reach{'es' if n == 1 else ''} a write sent by an ORM session (flush, commit or save) outside a loop: "
                     "not listed, there is no statement text to measure")
    if out.get("not_listed"):
        n = out["not_listed"]
        notes.append(f"{n} unchanged quer{'ies' if n != 1 else 'y'} reached through new calls outside a loop, not listed: behind a helper, "
                     "a write, or no table read; each runs once more per call (a hot caller in [heat.entries] lists them; "
                     "--all lists them)")
    if doc.get("replaced"):
        n = doc["replaced"]
        notes.append(f"{n} changed call{'s' if n != 1 else ''} not followed: each replaces a call the base made at the same place "
                     "(a rename, other arguments)")
    if out["over_limit"]:
        notes.append(f"{out['over_limit']} more statement{'s' if out['over_limit'] != 1 else ''} reached through a new call not listed ([prove] max_reached_items = {cap})")
