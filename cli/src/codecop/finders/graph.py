"""The call graph the repeated-work finders walk (finders/repeat.py): the one discovery builds (discover/origins.build,
tree-sitter, every language it has a reader for), built once per finders run with each function's calls kept so a hop
can be cited at its call line, plus the inventory's statements placed in the functions that hold them.

What is read: the repository's source files of a language with a call graph (Python, Go, Rust, Java, TypeScript and
JavaScript, front-end files included: a timer in a page reaches a route through them), tests left out. A language with
source files and no call graph (Kotlin, Ruby, Elixir) is said in `missing`, so the finders' coverage names it instead
of listing nothing in silence. With no inventory (no discovery ran) there are no statements: `no_inventory`.
"""

from __future__ import annotations

import os
import re
from collections import deque

READ_KINDS = ("select", "unknown", "other")
# method names of the standard libraries: a call to one is never taken for a same-file function of that name
COMMON = frozenset("clone map get len into iter push insert to_string to_owned unwrap from new default as_ref collect extend "
                   "filter find contains keys values items append join split format send next fmt eq cmp hash parse".split())
API_PATH = re.compile(r"""['"`](/[\w\-./{}$:@]*\w[\w\-./{}$:@]*)['"`]""")


def _norm_path(p: str) -> list[str]:
    p = re.sub(r"\$\{[^}]*\}", "*", p.split("?")[0])
    segs = [s for s in p.strip("/").split("/") if s]
    return ["*" if (s.startswith((":", "{", "<", "*")) or s == "*") else s.lower() for s in segs]


def _tail_match(a: list[str], b: list[str]) -> bool:
    """One path ends with the other (two segments at least, a parameter matches anything)."""
    if min(len(a), len(b)) < 2:
        return False
    for x, y in zip(reversed(a), reversed(b)):
        if x != y and "*" not in (x, y):
            return False
    return sum(1 for x in a if x != "*") >= 2 and sum(1 for y in b if y != "*") >= 2


class Graph:
    def __init__(self, ctx):
        from ..discover import LANG_BY_EXT
        from ..discover import origins
        from ..discover.base import is_test_path
        self.ctx = ctx
        by_lang: dict[str, list[str]] = {}
        src_langs: dict[str, int] = {}
        for f in ctx.all_files:
            lang = LANG_BY_EXT.get(os.path.splitext(f)[1])
            if not lang or is_test_path(f) or "node_modules/" in f:
                continue
            src_langs[lang] = src_langs.get(lang, 0) + 1
            by_lang.setdefault(lang, []).append(f)
        self.missing = sorted(l for l in src_langs if l not in origins.LANGS)
        self.files_by_lang = src_langs
        was = origins.KEEP_CALLS
        origins.KEEP_CALLS = True
        try:
            self.ix, self.langs, self.entries, callers = origins.build(ctx.root, {l: fs for l, fs in by_lang.items() if l in origins.LANGS},
                                                                      origins.load_entry_rules())
        finally:
            origins.KEEP_CALLS = was
        self.fns = self.ix.fns
        self.callers = callers
        self.callees: dict[int, list[int]] = {}
        for callee, who in callers.items():
            for c in who:
                self.callees.setdefault(c, []).append(callee)
        self.no_inventory = ctx.inventory is None
        self.reads: dict[int, list[dict]] = {}
        for s in ctx.statements():
            if (s.get("statement") or "unknown") not in READ_KINDS:
                continue
            fn = self.ix.at_line(s["file"], int(s["line"]))
            if fn is not None:
                self.reads.setdefault(fn.id, []).append(s)
        self.target_of: dict[int, list] = {}
        for e in self.entries:
            for t in e.targets:
                self.target_of.setdefault(t.id, []).append(e)
        self._routes = None
        self._next: dict[int, list[int]] = {}

    # ---------------------------------------------------------------- lookups
    def at(self, rel: str, line: int):
        return self.ix.at_line(rel, line)

    def call_line(self, caller, callee) -> int:
        """The line in `caller` that calls `callee` (by name), else the callee's own first line."""
        for c in caller.calls or ():
            if c[1] == callee.name:
                return int(c[3])
        return 0

    def calls_in(self, fn, a: int, b: int) -> list:
        """Callees of `fn` called on lines a..b (by name), and functions defined inside a..b (closures, callbacks)."""
        names = {c[1] for c in (fn.calls or ()) if a <= int(c[3]) <= b}
        out = [self.fns[t] for t in self.callees.get(fn.id, ()) if self.fns[t].name in names]
        # a call the graph left unresolved (a method on a local value whose type it did not follow): the function of
        # that name defined in the same file, when there is exactly one
        for name in names - {f.name for f in out} - COMMON:
            same = [g for g in self.ix.by_file.get(fn.file, ()) if g.name == name and g.id != fn.id and not g.module]
            if len(same) == 1:
                out.append(same[0])
        for g in self.ix.by_file.get(fn.file, ()):
            if g.id != fn.id and a <= g.start <= b and g.lex is not None and g.lex.id == fn.id:
                out.append(g)
        seen, uniq = set(), []
        for g in out:
            if g.id not in seen:
                seen.add(g.id)
                uniq.append(g)
        return uniq

    def next_of(self, fid: int) -> list[int]:
        """Callees of a function: the graph's, plus unresolved calls to a function of that name unique in the same file."""
        got = self._next.get(fid)
        if got is None:
            fn = self.fns[fid]
            got = list(self.callees.get(fid, ()))
            if fn.calls and not fn.module:
                have = {self.fns[c].name for c in got}
                by_name: dict[str, list] = {}
                for g in self.ix.by_file.get(fn.file, ()):
                    if not g.module and g.id != fid:
                        by_name.setdefault(g.name, []).append(g.id)
                for c in fn.calls:
                    if c[1] not in have and c[1] not in COMMON and len(by_name.get(c[1], ())) == 1:
                        got.append(by_name[c[1]][0])
                        have.add(c[1])
            self._next[fid] = got
        return got

    def where(self, fn) -> str:
        return f"{fn.file}:{fn.start}"

    # ---------------------------------------------------------------- walks
    def reach(self, starts, depth: int = 6, max_nodes: int = 3000) -> list[tuple[dict, list]]:
        """Statements reached from the functions `starts` (inclusive) within `depth` calls: [(site, path of Fn)]."""
        parent, hop = {}, {}
        todo = deque()
        for f in starts:
            if f.id not in hop:
                hop[f.id], parent[f.id] = 0, None
                todo.append(f.id)
        out = []
        while todo and len(hop) <= max_nodes:
            fid = todo.popleft()
            for s in self.reads.get(fid, ()):
                path, k = [], fid
                while k is not None:
                    path.append(self.fns[k])
                    k = parent[k]
                out.append((s, list(reversed(path))))
            if hop[fid] >= depth:
                continue
            for nxt in self.next_of(fid):
                if nxt not in hop and not self.fns[nxt].test:
                    hop[nxt], parent[nxt] = hop[fid] + 1, fid
                    todo.append(nxt)
        return out

    def reached_fns(self, starts, depth: int = 4, max_nodes: int = 400) -> list[tuple[object, list]]:
        """Every function reached from `starts` within `depth` calls, with its path."""
        parent, hop, order = {}, {}, []
        todo = deque()
        for f in starts:
            if f.id not in hop:
                hop[f.id], parent[f.id] = 0, None
                todo.append(f.id)
        while todo and len(order) < max_nodes:
            fid = todo.popleft()
            path, k = [], fid
            while k is not None:
                path.append(self.fns[k])
                k = parent[k]
            order.append((self.fns[fid], list(reversed(path))))
            if hop[fid] >= depth:
                continue
            for nxt in self.next_of(fid):
                if nxt not in hop:
                    hop[nxt], parent[nxt] = hop[fid] + 1, fid
                    todo.append(nxt)
        return order

    def entry_above(self, fn, depth: int = 6, kinds=("http",)):
        """The nearest entry point of these kinds whose handler reaches `fn` (walking callers), with the path down."""
        parent, hop = {fn.id: None}, {fn.id: 0}
        todo = deque([fn.id])
        while todo:
            fid = todo.popleft()
            for e in self.target_of.get(fid, ()):
                if e.kind in kinds:
                    path, k = [], fid
                    while k is not None:
                        path.append(self.fns[k])
                        k = parent[k]
                    return e, path
            if hop[fid] >= depth or len(hop) > 2000:
                continue
            for up in self.callers.get(fid, ()):
                if up not in hop:
                    hop[up], parent[up] = hop[fid] + 1, fid
                    todo.append(up)
        return None, []

    # ---------------------------------------------------------------- routes from front-end paths
    def routes(self) -> list[tuple[list[str], str, object]]:
        if self._routes is None:
            out = []
            for e in self.entries:
                if e.kind != "http":
                    continue
                method, _, path = e.name.partition(" ")
                if path:
                    out.append((_norm_path(path), method.upper(), e))
            self._routes = out
        return self._routes

    def route_for(self, literal: str, method_hint: str = ""):
        want = _norm_path(literal)
        hits = [(m, e, segs) for segs, m, e in self.routes() if _tail_match(want, segs)]
        if not hits:
            return None
        # the routes that agree on the most literal segments (a full path beats a shorter tail that also fits)
        score = {id(e): sum(1 if x != "*" else 0.5 for x, y in zip(reversed(want), reversed(segs)) if x == y) - abs(len(want) - len(segs))
                 for m, e, segs in hits}
        top = max(score.values())
        hits = [(m, e) for m, e, segs in hits if score[id(e)] == top]
        if method_hint:
            exact = [(m, e) for m, e in hits if m == method_hint]
            hits = exact or hits
        return hits[0][1] if len({id(e) for _, e in hits}) <= 3 else None


def fmt_hops(path, g: Graph) -> str:
    """'a (f.rs:10) -> b (g.rs:40, called at f.rs:12)': the functions on a path with the line each is called on."""
    parts = []
    for i, f in enumerate(path):
        at = f"{f.file}:{f.start}"
        if i:
            cl = g.call_line(path[i - 1], f)
            if cl:
                at += f", called at :{cl}" if path[i - 1].file == f.file else f", called at {path[i - 1].file}:{cl}"
        parts.append(f"{f.name or '?'} ({at})")
    return " -> ".join(parts)
