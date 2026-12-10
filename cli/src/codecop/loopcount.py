"""Loops whose item count the code itself bounds small: a problem there is real but low value.

A loop benchmark's "Problem found, no fix yet" (a batch that needs another fix) says what batching would change. It does
not say how many items the loop sees. When the code shows the count is small and bounded, the loop costs a few round
trips at most, and the finding is set aside as low value (state nothing_to_gain) with what the code shows, never as a
problem. When the count is unknown or grows with the data, nothing changes.

What counts as the code showing it (read from the repository and the inventory, no agent):

  literal or constant  the loop walks a list written in the source (discover's count: a literal, `range(5)`, a module
                       constant), or a variable that falls back to a module constant list (`stages or ALL_STAGES`, a
                       parameter defaulting to one), followed to the callers in the same file when the list is a
                       parameter, and through a list filled one item per turn of an earlier loop
  a capped read        the loop walks the rows of a statement with a literal LIMIT (a page, a capped batch)
  a stated cap         context.py's sizing readers (a page size or a cap the code states)
  outer loops          every loop around it (in the function, or in callers on the same path) must be bounded too; the
                       count is the product. A capped page inside a paging loop is never small
  a script by hand     every statement of the loop runs only from programs (inventory role script, tooling or
                       migration), and the loop's own file is a program's entry: a `__main__` guard, a shebang, or a
                       scripts/bin/migrations path. One run by hand is not a hot path, whatever the count

Setting: `[blockers] loop_small_items` (default 100): the largest bounded count that is small.
"""

from __future__ import annotations

import re
from pathlib import Path

SMALL = "loop_count_small"
BY_HAND = "loop_in_script_run_by_hand"
REASONS = (SMALL, BY_HAND)
LIMIT_RX = re.compile(r"\bLIMIT\s+(\d+)\s*(?:OFFSET\b[^;]*)?;?\s*$", re.I)
WRAP = re.compile(r"^(?:\w+\.)?(?:enumerate|sorted|set|list|reversed|tuple|iter|frozenset|Object\.(?:entries|values|keys))\((.*)\)$", re.S)
FALLBACK = re.compile(r"(?:\bor\b|\?\?|\|\|)\s*(?:list\(|\[\.\.\.|\w+\.copy\()?\s*([A-Z][A-Z0-9_]+)\b")
SCRIPT_PATH = re.compile(r"(^|/)(?:scripts?|bin|migrations?|migrate|seeds?)/", re.I)
SCRIPT_GUARD = re.compile(r"(?m)^if\s+__name__\s*==\s*['\"]__main__['\"]\s*:|^#!/usr/bin/env\s+(?:node|python3?|ruby|bash|sh|deno|bun)\b|"
                          r"^require\.main\s*===?\s*module\b")
SCRIPT_ROLES = ("script", "tooling", "migration")


def _settings(settings: dict | None) -> dict:
    from .blockers import settings_of
    return settings_of(settings)


class _Files:
    def __init__(self, root):
        self.root = Path(root) if root else None
        self.cache: dict[str, list[str] | None] = {}

    def lines(self, rel: str) -> list[str] | None:
        if rel not in self.cache:
            try:
                self.cache[rel] = (self.root / rel).read_text(errors="replace").splitlines() if self.root and rel else None
            except OSError:
                self.cache[rel] = None
        return self.cache[rel]


def _short(function: str) -> str:
    return re.split(r"[.)]\s*", str(function or ""))[-1].strip()


def _def_line(lines: list[str], name: str, before: int) -> int | None:
    """0-based line of the last definition of `name` above line `before` (1-based)."""
    rx = re.compile(r"^\s*(?:(?:export|async|public|private|protected|static|pub)\s+)*(?:def|func|fn|function)\s+(?:\([^)]*\)\s*)?"
                    + re.escape(name) + r"\s*[(<\[]|^\s*(?:(?:public|private|protected|static|async)\s+)*" + re.escape(name)
                    + r"\s*\([^)]*\)\s*(?::\s*[\w<>\[\]|, ]+)?\s*\{")
    for i in range(min(before, len(lines)) - 1, -1, -1):
        if rx.search(lines[i]):
            return i
    return None


def _enclosing(lines: list[str], line: int) -> tuple[int, str] | None:
    """(0-based def line, name) of the function holding line `line` (1-based): the nearest definition above it."""
    rx = re.compile(r"^\s*(?:(?:export|async|public|private|protected|static|pub)\s+)*(?:def|func|fn|function)\s+(?:\([^)]*\)\s*)?(\w+)\s*[(<\[]")
    for i in range(min(line, len(lines)) - 1, -1, -1):
        m = rx.search(lines[i])
        if m:
            return i, m.group(1)
    return None


def _statement(lines: list[str], i: int) -> str:
    """The text from line i (0-based) until its brackets close (at most 12 lines)."""
    out, depth = [], 0
    for j in range(i, min(i + 12, len(lines))):
        out.append(lines[j])
        depth += sum(lines[j].count(c) for c in "([{") - sum(lines[j].count(c) for c in ")]}")
        if depth <= 0:
            break
    return " ".join(" ".join(out).split())


def _module_const(lines: list[str], name: str) -> int | None:
    """Items of a module-level literal list named `name` (at the left margin), None when there is none."""
    from .discover.loops import _top_level_items
    rx = re.compile(r"^(?:(?:export|pub|public|private|protected)\s+)*(?:(?:const|var|let|static|final)\s+)*(?:[\w<>\[\],.]+\s+)?"
                    + re.escape(name) + r"\b(?:\s+[\w\[\].*]+)?\s*(?::[^=]+)?=\s*(.*)$")
    for i, ln in enumerate(lines):
        m = rx.match(ln)
        if m:
            text = _statement([m.group(1)] + lines[i + 1:], 0).rstrip(";")
            text = re.sub(r"^\[\][\w.*]+\s*\{", "[]x{", text)      # Go `[]string{...}`
            return _top_level_items(text)
    return None


def _unwrap(expr: str) -> str:
    text = " ".join(str(expr or "").split())
    for _ in range(4):
        m = WRAP.match(text)
        if not m:
            break
        text = m.group(1).split(",")[0].strip() if m.group(1).count("(") == 0 else m.group(1).strip()
    text = re.sub(r"\.(?:items|values|keys)\(\)$", "", text)
    return text


class _Bounds:
    def __init__(self, root, inventory: dict | None):
        self.files = _Files(root)
        self.sites = (inventory or {}).get("call_sites") or []

    def _limit_at(self, rel: str, lo: int, hi: int) -> tuple[int, str] | None:
        got = [s for s in self.sites if s.get("file") == rel and lo <= int(s.get("line") or 0) <= hi and s.get("statement") == "select"]
        for s in got:
            m = LIMIT_RX.search(str(s.get("sql") or "").strip())
            if m:
                return int(m.group(1)), f"the rows of a read with LIMIT {m.group(1)} ({rel}:{s.get('line')})"
        return None

    def expr(self, rel: str, expr: str, fn_line: int, at: int, depth: int = 0) -> tuple[int, str] | None:
        """The bound of what `expr` holds at line `at` (1-based) of the function starting at fn_line (0-based)."""
        lines = self.files.lines(rel)
        if lines is None or depth > 4:
            return None
        text = _unwrap(expr)
        m = FALLBACK.search(text)
        if m:
            n = _module_const(lines, m.group(1))
            if n is not None:
                return n, f"falls back to {m.group(1)}, a list of {n} written in {rel}"
        from .discover.loops import _top_level_items
        n = None if re.search(r"\bfor\b.+\bin\b", text) else _top_level_items(text)     # a comprehension is not a literal
        if n:
            return n, f"a literal list of {n}"
        if re.fullmatch(r"[A-Z][A-Z0-9_]+", text):
            n = _module_const(lines, text)
            return (n, f"{text}, a list of {n} written in {rel}") if n is not None else None
        if not re.fullmatch(r"[A-Za-z_]\w*", text):
            return None
        name = text
        assign = re.compile(r"^\s*(?:(?:let|const|var|final)\s+)?" + re.escape(name) + r"\s*(?::[^=]*)?(?::=|=)(?!=)\s*(.*)$")
        last = None
        for i in range(fn_line + 1, min(at - 1, len(lines))):
            mm = assign.match(lines[i])
            if mm:
                last = i
        if last is not None:
            rhs = _statement([assign.match(lines[last]).group(1)] + lines[last + 1:], 0)
            got = self._limit_at(rel, last + 1, last + 1 + rhs.count("(") + 3) if re.search(r"\(", rhs) else None
            if got:
                return got
            if re.fullmatch(r"\[\]|\[\][\w.*]+\{\}|list\(\)|nil|new\s+\w+(?:<[^>]*>)?\(\)", rhs.strip()):
                return self._filled(rel, name, fn_line, last, at, depth)
            if FALLBACK.search(rhs) or re.fullmatch(r"[\w.()\[\], ]+", rhs):
                return self.expr(rel, rhs, fn_line, last + 1, depth + 1)
            return None
        return self._parameter(rel, name, fn_line, depth)

    def _filled(self, rel: str, name: str, fn_line: int, start: int, at: int, depth: int) -> tuple[int, str] | None:
        """A list emptied, then filled one item per turn of an earlier loop: at most that loop's count."""
        lines = self.files.lines(rel) or []
        push = re.compile(r"\b" + re.escape(name) + r"\s*(?:\.(?:append|push|add)\(|=\s*append\(\s*" + re.escape(name) + r"\b)")
        first = next((i for i in range(start + 1, min(at - 1, len(lines))) if push.search(lines[i])), None)
        if first is None:
            return None
        for i in range(first - 1, start, -1):
            m = re.match(r"^\s*for\s+(?:\(?[\w, ]+\)?\s+in\s+(.+?)\s*:|[\w, ]+:?=\s*range\s+(.+?)\s*\{|\(?.*?\b(?:of|in)\s+(.+?)\)\s*\{?)\s*$", lines[i])
            if m:
                got = self.expr(rel, m.group(1) or m.group(2) or m.group(3), fn_line, i + 1, depth + 1)
                return (got[0], f"filled one item per turn of the loop at line {i + 1}: {got[1]}") if got else None
        return None

    def _parameter(self, rel: str, name: str, fn_line: int, depth: int) -> tuple[int, str] | None:
        """A parameter: its default when a constant list, else what every caller in the same file passes."""
        lines = self.files.lines(rel) or []
        sig = _statement(lines, fn_line)
        m = re.search(r"\(([^)]*)\)", sig[sig.find("("):] if "(" in sig else "")
        params = [p.strip() for p in (m.group(1) if m else "").split(",") if p.strip()]
        names = [re.split(r"[:=\s]", p.lstrip("*&"))[0] for p in params]
        if name not in names:
            return None
        d = re.search(r"=\s*([A-Z][A-Z0-9_]+)\b", params[names.index(name)])
        if d:
            n = _module_const(lines, d.group(1))
            if n is not None:
                return n, f"defaults to {d.group(1)}, a list of {n} written in {rel}"
        pos = names.index(name) - (1 if names and names[0] in ("self", "cls") else 0)
        fname = _enclosing(lines, fn_line + 1)
        if not fname or pos < 0:
            return None
        call = re.compile(r"(?<![\w])(?:self\.|this\.|\w+\.)?" + re.escape(fname[1]) + r"\(")
        best = None
        for i, ln in enumerate(lines):
            if i == fn_line:
                continue
            for mm in call.finditer(ln):
                args = _args(_statement([ln[mm.end() - 1:]] + lines[i + 1:], 0))
                if args is None or pos >= len(args) or "=" in args[pos]:
                    return None
                holder = _enclosing(lines, i + 1)
                got = self.expr(rel, args[pos], holder[0], i + 1, depth + 1) if holder else None
                if got is None:
                    return None
                best = got if best is None or got[0] > best[0] else best
        return (best[0], f"every caller in {rel} passes {best[1]}") if best else None

    def loop(self, lp: dict, driver_ids: set[str] | None = None) -> tuple[int, str] | None:
        """The bound of one loop (a pattern's loop or a loop_context entry), None when the code does not show one."""
        n = lp.get("count") or lp.get("bound")
        if isinstance(n, int) and n > 0:
            return n, "a literal list or count"
        if driver_ids:
            for s in self.sites:
                if str(s.get("id")) in driver_ids:
                    m = LIMIT_RX.search(str(s.get("sql") or "").strip())
                    if m:
                        return int(m.group(1)), f"the rows of a read with LIMIT {m.group(1)} ({s.get('file')}:{s.get('line')})"
        rel, line = lp.get("file") or "", int(lp.get("line") or 0)
        lines = self.files.lines(rel)
        if not lines or not line or not lp.get("over"):
            return None
        start = _def_line(lines, _short(lp.get("function") or ""), line) if lp.get("function") else None
        if start is None:
            got = _enclosing(lines, line)
            start = got[0] if got else None
        if start is None:
            return None
        return self.expr(rel, lp["over"], start, line)


def _args(text: str) -> list[str] | None:
    """The top-level arguments of `(a, b(c), d)`; None when the text does not close."""
    if not text.startswith("("):
        return None
    out, depth, cur = [], 0, ""
    for c in text:
        if c in "([{":
            depth += 1
            if depth == 1:
                continue
        elif c in ")]}":
            depth -= 1
            if depth == 0:
                out.append(cur.strip())
                return [a for a in out if a]
        elif c == "," and depth == 1:
            out.append(cur.strip())
            cur = ""
            continue
        cur += c
    return None


def _outer(p: dict, by_id: dict) -> list[dict]:
    """Loops around the pattern's loop, from its members' loop_context: listed after it (nearest first) on a path that
    extends its own (the same function, or callers on the way to it)."""
    lp = (p.get("loops") or [{}])[0]
    out, seen = [], set()
    for m in p.get("members") or []:
        ctx = (by_id.get(str(m.get("site_id"))) or {}).get("loop_context") or []
        at = next((i for i, c in enumerate(ctx) if c.get("file") == lp.get("file") and c.get("line") == lp.get("line")), None)
        if at is None:
            continue
        own = list(ctx[at].get("path") or [])
        for c in ctx[at + 1:]:
            if list(c.get("path") or [])[:len(own)] == own and (c.get("file"), c.get("line")) not in seen:
                seen.add((c.get("file"), c.get("line")))
                out.append(c)
    return out


def small_count(p: dict, root, out_dir=None, inventory: dict | None = None, limit: int = 100) -> tuple[int, str] | None:
    """(items, what the code shows) when every loop that repeats the pattern's statements is bounded by the code and the
    product is at most `limit`; None otherwise."""
    lp = (p.get("loops") or [None])[0]
    if not lp or not root:
        return None
    b = _Bounds(root, inventory)
    got = b.loop(lp, {str(x) for x in (p.get("driver") or {}).get("site_ids") or []})
    if got is None:
        from . import ctxgate
        cap = ctxgate.loop_cap(root, out_dir, lp)
        got = (int(cap[0]), f"the code's bound ({cap[1]})") if cap and cap[0] else None
    if got is None:
        return None
    n, words = got
    for inner in (p.get("loops") or [])[1:]:        # inner loops (time windows, nested lists) multiply each turn
        g = b.loop(inner)
        if g is None:
            return None
        n, words = n * g[0], f"{words}; times {g[1]}"
    by_id = {str(s.get("id")): s for s in b.sites}
    for c in _outer(p, by_id):
        g = b.loop(c)
        if g is None:
            return None
        n, words = n * g[0], f"{words}; inside a loop at {c.get('file')}:{c.get('line')} ({g[1]})"
    return (n, words) if n <= limit else None


def run_by_hand(p: dict, root, inventory: dict | None = None) -> str | None:
    """What shows the loop runs only in a script started by hand, or None."""
    lp = (p.get("loops") or [None])[0]
    if not lp or not root:
        return None
    by_id = {str(s.get("id")): s for s in (inventory or {}).get("call_sites") or []}
    roles = {(by_id.get(str(m.get("site_id"))) or {}).get("role") for m in p.get("members") or []}
    if not roles or not roles <= set(SCRIPT_ROLES):
        return None
    rel = lp.get("file") or ""
    if SCRIPT_PATH.search(rel):
        return f"its statements run only from programs, and {rel} sits in a scripts or migrations directory"
    lines = _Files(root).lines(rel) or []
    if SCRIPT_GUARD.search("\n".join(lines)):
        return f"its statements run only from programs, and {rel} is a program's entry (a script guard or shebang)"
    return None


def set_aside(e: dict, p: dict, root, out_dir=None, inventory: dict | None = None, settings: dict | None = None) -> bool:
    """Turn a loop pattern's "Problem found, no fix yet" into low value when the code bounds it small or it runs in a
    script by hand; undo an earlier pass's own change first (the report recomputes). True when it changed."""
    o = e.get("outcome") or {}
    if o.get("reason") in REASONS and isinstance((o.get("evidence") or {}).get("was"), dict):
        e["outcome"] = o = o["evidence"]["was"]
    if o.get("state") != "blocked" or not p:
        return False
    cfg = _settings(settings)
    limit = int(cfg.get("loop_small_items") or 0)
    hand = run_by_hand(p, root, inventory)
    got = None if hand or not limit else small_count(p, root, out_dir, inventory, limit)
    if not hand and not got:
        return False
    ev = {"was": o, "problem": o.get("reason")}
    if hand:
        e["outcome"] = {"state": "nothing_to_gain", "reason": BY_HAND, "next_step": "none", "evidence": {**ev, "basis": hand}}
    else:
        e["outcome"] = {"state": "nothing_to_gain", "reason": SMALL, "next_step": "none",
                        "evidence": {**ev, "items": got[0], "basis": got[1], "thresholds": {"loop_small_items": limit}}}
    return True
