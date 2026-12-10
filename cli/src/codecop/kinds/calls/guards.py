"""What a call without a timeout must pass before it is reported at all, and what is known about its body.

  the global        `fetch` bound in the file (a parameter, a local, a destructured field) is not the runtime's fetch
  a bundled asset   `fetch(new URL("...", import.meta.url))` reads a file shipped with the code, not an upstream
  bounded above     the function that makes the call is reached only through callers that bound the wait: a Promise.race
                    against a timer, a timeout wrapper, Effect.timeout. Callers are followed by name, up to `depth` calls up
                    (a method that only hands on to the same name does not count as a call up)
  a streamed body   the response is a file or a stream (arrayBuffer, blob, the body handed on) or the request uploads one:
                    a total timeout also cuts the body, so no fixed short timeout is proposed

Reads source text only; nothing of the repository runs.
"""

from __future__ import annotations

import re
from pathlib import Path

from ...discover.base import read_text
from ..regex.extract import _ancestors, _t, _walk, parser

FUNCS = ("function_declaration", "method_definition", "function_expression", "arrow_function", "function", "generator_function_declaration")
TIMER = re.compile(r"(?i)timeout|setTimeout|\btimer\b|\bsleep\b|\bdelay\b|deadline")
WRAPPER = re.compile(r"(?i)(^|\.)\w*timeout\w*$")
STREAM = re.compile(r"\.(?:arrayBuffer|blob)\(\)|\b(?:r|res|resp|\w*[rR]esponse|\w*Res)\.body\b|octet-stream|\bnew FormData\b|"
                    r"\bbody:\s*\w*[fF]ormData\b|\bpipeline\(|\.pipe(?:To|Through)?\(|createWriteStream")
PY_STREAM = re.compile(r"\bstream\s*=\s*True|\.iter_content\(|\.iter_lines\(|\bfiles\s*=|\.raw\b")
MAX_FILES = 40


def ts_bound(n, name: str, src: str) -> bool:
    """`name` is bound in the file or by a function around the call: not the runtime's global."""
    if re.search(rf"\b(?:const|let|var)\s+(?:\{{[^}}=]*\b{name}\b[^}}=]*\}}|{name})\s*[=:;,]|\bfunction\s+{name}\b", src):
        return True
    for a in _ancestors(n):
        if a.type not in FUNCS:
            continue
        params = a.child_by_field_name("parameters") or a.child_by_field_name("parameter")
        if params is not None and any(x.type in ("identifier", "shorthand_property_identifier_pattern") and _t(x) == name for x in _walk(params)):
            return True
    return False


def bundled_asset(args) -> bool:
    return bool(args) and args[0].type == "new_expression" and "import.meta.url" in _t(args[0])


def ts_stream(n, fn) -> bool:
    """The call's response or request body is a file or a stream (read from the statement of the call onwards)."""
    stmt = n
    while stmt.parent is not None and stmt.parent.type not in ("statement_block", "program") and (fn is None or stmt.parent.id != fn.id):
        stmt = stmt.parent
    text = _t(stmt)
    if fn is not None:
        text += fn.text[max(0, stmt.end_byte - fn.start_byte):][:1500].decode("utf-8", "replace")
    return bool(STREAM.search(text))


def ts_per_call_options(n, fn) -> str:
    """Why a client's options are this call's own: a value in them is a parameter of the function, a local built in it, or
    the object's state (a pinned address lookup, a tenant's URL or key). One shared client would drop them."""
    args = n.child_by_field_name("arguments")
    if args is None or fn is None:
        return ""
    if any(x.type == "this" for x in _walk(args)):
        return "built from the object's own settings: one shared client would mix them"
    names = {_t(x) for x in _walk(args) if x.type in ("identifier", "shorthand_property_identifier")
             and not (x.parent is not None and x.parent.type == "member_expression" and x.parent.child_by_field_name("property") == x)}
    params = fn.child_by_field_name("parameters") or fn.child_by_field_name("parameter")
    own = {_t(x) for x in _walk(params) if x.type in ("identifier", "shorthand_property_identifier_pattern")} if params is not None else set()
    body = fn.child_by_field_name("body")
    if body is not None:
        own |= set(re.findall(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)", _t(body)))
    hit = sorted(names & own)
    return f"built from this call's own values ({', '.join(hit)[:60]}): one shared client would drop them" if hit else ""


def _holder(n) -> str:
    """The name of the function a call sits in: its own name, the variable it is assigned to, or the property it is the value of."""
    for a in _ancestors(n):
        if a.type not in FUNCS:
            continue
        nm = a.child_by_field_name("name")
        if nm is not None:
            return _t(nm)
        p = a.parent
        if p is not None and p.type == "variable_declarator":
            return _t(p.child_by_field_name("name"))
        if p is not None and p.type == "pair":
            return _t(p.child_by_field_name("key")).strip("'\"")
        if p is not None and p.type == "assignment_expression":
            return _t(p.child_by_field_name("left")).split(".")[-1]
    return ""


def _bounded_here(n) -> str:
    """The construct around a call (inside its own function) that bounds its wait."""
    for a in _ancestors(n):
        if a.type in FUNCS:
            return ""
        if a.type == "call_expression":
            callee = _t(a.child_by_field_name("function"))
            if WRAPPER.search(callee):
                return callee[:40]
            if callee.endswith("Promise.race") and TIMER.search(_t(a)):
                return "Promise.race against a timer"
            if callee.endswith(".pipe") and re.search(r"\b(?:Effect|Stream|Schedule)\.timeout\w*\(", _t(a)):
                return "Effect.timeout"
    return ""


class Callers:
    """Callers of a function by name over the repository's TypeScript/JavaScript files (parsed on demand, memoised)."""

    def __init__(self, root: Path, files: list[str]):
        self.root, self.files = Path(root), [f for f in files if not f.endswith(".d.ts")]
        self._text: dict = {}
        self._calls: dict = {}

    def _src(self, rel: str) -> str:
        if rel not in self._text:
            self._text[rel] = read_text(self.root / rel) or ""
        return self._text[rel]

    def calls_of(self, name: str) -> list[tuple[str, str, str]] | None:
        """[(file, holder, bound by)] of the calls of `name`; None when it is called from too many files to follow."""
        if name in self._calls:
            return self._calls[name]
        rx = re.compile(rf"(?<![\w$]){re.escape(name)}\s*(?:<[^;(){{}}]*>)?\s*\(")
        hits = [f for f in self.files if name in self._src(f) and rx.search(self._src(f))]
        out: list | None = []
        if len(hits) > MAX_FILES:
            out = None
        else:
            for rel in hits:
                tree = parser("tsx" if rel.endswith((".tsx", ".jsx", ".js", ".mjs", ".cjs")) else "ts").parse(self._src(rel).encode())
                for c in _walk(tree.root_node):
                    if c.type != "call_expression":
                        continue
                    callee = c.child_by_field_name("function")
                    if callee is None:
                        continue
                    last = callee.child_by_field_name("property") if callee.type == "member_expression" else callee
                    if last is None or _t(last).lstrip("#") != name.lstrip("#"):
                        continue
                    out.append((rel, _holder(c), _bounded_here(c)))
        self._calls[name] = out
        return out

    def bounded(self, name: str, depth: int = 2) -> str:
        """Why every caller found of `name` bounds its wait ('' when one does not, or none is found)."""
        if not name or name in ("constructor", "an inline handler"):
            return ""
        seen, frontier, how = {name}, [(name, 0)], ""
        while frontier:
            cur, hop = frontier.pop()
            calls = self.calls_of(cur)
            if calls is None:
                return ""
            if not calls and cur != name:
                return ""           # a holder nothing calls by name: not shown bounded
            for rel, holder, bound in calls:
                if bound:
                    how = how or f"{bound} around {cur}, {rel}"
                    continue
                if holder == cur or holder in seen:
                    continue        # handed on under the same name
                if not holder or hop >= depth:
                    return ""
                seen.add(holder)
                frontier.append((holder, hop + 1))
        return f"the caller bounds the wait ({how})" if how else ""
