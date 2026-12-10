"""Code no entry point is seen running, tied to the entry points that reach it with the inventory's call graph (parsed,
no model).

The readers after the inventory (ClickHouse insert calls, message subjects, wrappers) find a write, a send or a call in
a function, and reach.py's text call graph ties it to entry points only for Java, Go, JavaScript and TypeScript. For the
other languages the inventory's own call graph (discover/origins.py, tree-sitter: Python, Rust, Go, Java) is kept from
the discover run and walked up from the function holding the line, the same way the inventory traces its statements:
callers first through calls whose target is certain, then through calls matched to several definitions (said as
`guessed`). A function the caller only names as an argument of a constructor of one of the repository's own classes
(`Store(on_save=persist)`) is kept by that object and run by its methods later: the function that builds the object (a
getter every reader goes through) does not run it, so that edge is not followed. Each entry point reached gets the link, with the functions on the way (`via`); the function's own link goes.
An entry point the inventory found but listed no statement for (a loop spawned at start-up) is added. A line no entry
point reaches keeps its function as the writer: loose.py asks what runs it.
"""

from __future__ import annotations

import os
import re
from collections import deque

from . import base
from .model import Map

LANG_OF = {".py": "python", ".rs": "rust", ".go": "go", ".java": "java"}


def _file_line(at_: str) -> tuple[str, int] | None:
    f, _, n = (at_ or "").rpartition(":")
    n = n.split("-")[0]
    return (f, int(n)) if f and n.isdigit() else None


HANDED_TO = re.compile(r"(?:\bnew\s+)?([A-Za-z_]\w*)(?:::new|\.new)?\s*$")


class Tracer:
    def __init__(self, graph: dict, src: base.Source | None = None):
        self.src = src
        self._classes: set[str] | None = None
        self._kept: dict[tuple[int, int], bool] = {}
        self.ix = graph["ix"]
        self.entries = graph["entries"]
        self.callers = graph["callers"]
        self.depth = int(graph.get("max_depth") or 10)
        self.nodes = int(graph.get("max_nodes") or 4000)
        self.by_target: dict[int, list[int]] = {}
        for i, e in enumerate(self.entries):
            if e.kind == "test":
                continue
            for t in e.targets:
                self.by_target.setdefault(t.id, []).append(i)
        self.cache: dict[int, dict[int, tuple[bool, list[int]]]] = {}

    def fn_at(self, file: str, line: int):
        return self.ix.at_line(file, line)

    def kept(self, callee: int, caller: int) -> bool:
        """The caller only names `callee`, as an argument of a constructor of a class the repository defines: the
        object keeps the function (a callback, a sink) and its own methods run it, not the caller."""
        line = (getattr(self.ix, "named_only", None) or {}).get((callee, caller))
        if line is None or self.src is None:
            return False
        got = self._kept.get((callee, caller))
        if got is not None:
            return got
        if self._classes is None:
            self._classes = {re.split(r"\.|::", f.container)[-1] for f in self.ix.fns if f.container}
        fn, name = self.ix.fns[caller], self.ix.fns[callee].name
        ls = self.src.lines(fn.file)
        a = max(fn.start, line - 30, 1)
        text = "\n".join(ls[a - 1:line + 40])     # the line is the call's first line; the name may come lines later
        m = re.compile(rf"(?<!\w){re.escape(name)}\b").search(text, len("\n".join(ls[a - 1:line - 1])))
        text = text[:m.start()] if m else ""
        got, depth = False, 0
        for i in range(len(text) - 1, -1, -1):        # the innermost bracket left open before the name
            ch = text[i]
            if ch in ")]}":
                depth += 1
            elif ch in "([{":
                if depth == 0:
                    m = HANDED_TO.search(text[:i]) if ch == "(" else None
                    got = bool(m) and m.group(1) in self._classes
                    break
                depth -= 1
        self._kept[(callee, caller)] = got
        return got

    def reach(self, fid: int) -> dict[int, tuple[bool, list[int]]]:
        """Entry index -> (guessed, the functions from the entry's target down to `fid`)."""
        got = self.cache.get(fid)
        if got is not None:
            return got
        out: dict[int, tuple[bool, list[int]]] = {}
        for guessing in (False, True):     # certain calls first; a guess only where nothing certain reaches
            seen = {fid: -1}
            todo = deque([(fid, 0)])
            while todo:
                f, d = todo.popleft()
                for e in self.by_target.get(f, ()):
                    if e not in out:
                        path, cur = [], f
                        while cur != -1:
                            path.append(cur)
                            cur = seen[cur]
                        out[e] = (guessing, path)
                if d >= self.depth or len(seen) >= self.nodes:
                    continue
                for c in self.callers.get(f, ()):
                    if c in seen or (not guessing and (f, c) in self.ix.guessed) or self.kept(f, c):
                        continue
                    seen[c] = f
                    todo.append((c, d + 1))
            if out:
                break
        self.cache[fid] = out
        return out


def apply(m: Map, graph: dict | None, src: base.Source, most: int = 500) -> dict:
    """Re-point links from functions (`unit:`) in a language the call graph reads to the entry points reaching them
    (at most `most` per line, nearest first: the `max_origins` setting)."""
    if not graph:
        return {}
    tr = Tracer(graph, src)
    langs = set(graph.get("langs") or ())
    counts = {"lines": 0, "tied": 0, "entries_added": 0, "guessed": 0}
    keep, add = [], []
    for l in m.links:
        if not l["from"].startswith("unit:") or l["type"] not in ("writes", "reads", "calls"):
            keep.append(l)
            continue
        fl = _file_line(l.get("at") or "")
        lang = LANG_OF.get(os.path.splitext(fl[0])[1]) if fl else None
        if lang not in langs:
            keep.append(l)
            continue
        fn = tr.fn_at(*fl)
        hits = tr.reach(fn.id) if fn is not None else {}
        counts["lines"] += 1
        eids = []
        for e, (guessed, path) in sorted(hits.items(), key=lambda kv: (kv[1][0], len(kv[1][1])))[:most]:
            ent = tr.entries[e]
            row = {"kind": ent.kind, "name": ent.name, "file": ent.file, "line": ent.line,
                   "symbol": ent.targets[0].symbol if ent.targets else ""}
            eid = base.entry_id(m, row)
            if eid not in m.things:
                base.add_entries(m, {"entry_points": [row]}, src)
                if eid not in m.things:
                    continue
                m.things[eid]["found"] = "parsed"
                counts["entries_added"] += 1
            via = [tr.ix.fns[i].symbol for i in path]
            eids.append((eid, via, guessed))
        if not eids:
            keep.append(l)
            continue
        counts["tied"] += 1
        counts["guessed"] += all(g for _, _, g in eids)
        for eid, via, guessed in eids:
            n = {**l, "from": eid}
            if len(via) > 1:
                n["via"] = via[1:]
            if guessed:
                n["guessed"] = True
            add.append(n)
    if not counts["tied"]:
        return {k: v for k, v in counts.items() if v}
    m.links = keep
    m._link_keys = {(x["type"], x["from"], x["to"], x.get("at")) for x in keep}
    for l in add:
        m.link(l)
        th = m.things[l["from"]]
        if l["type"] == "writes":
            if {"writes": l["to"]} not in th["effects"]:
                th["effects"].append({"writes": l["to"]})
            st = m.things.get(l["to"])
            if st is not None:
                fb = [f for f in st.get("filled_by") or [] if not str(f.get("by", "")).startswith("unit:") or f.get("at") != l["at"]]
                row = {"by": l["from"], "how_often": base.how_often(th), "how": l.get("how") or "write", "at": l["at"]}
                st["filled_by"] = fb + ([row] if row not in fb else [])
        elif l["type"] == "reads":
            if l["to"] not in th["reads"]:
                th["reads"].append(l["to"])
        elif {"calls": l["to"]} not in th["effects"]:
            th["effects"].append({"calls": l["to"]})
    return {k: v for k, v in counts.items() if v}
