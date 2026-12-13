"""Outbound work per item of a loop, one call away (Python `ast`): the loop's body calls a function or method of the
repository (a helper), and the helper itself makes an outbound call or opens a connection. Exactly one call is followed;
the finding names the helper.

What a helper is read for, in its own body (never its callees' bodies):

  a call         an HTTP client verb, an LLM SDK method, a module-level `requests.` / `httpx.` verb (inloop.py's shapes), or one
                 handed to a thread: `asyncio.to_thread(request.execute)` / `run_in_executor(None, ...)` of a Google API
                 request or of a known client's method                                           -> scenario `calls_in_loop`
  a connection   a mail or file-transfer connection built there (`imaplib` / `aioimaplib`, `smtplib` / `aiosmtplib`,
                 `poplib`, `ftplib`), or obtained from a function of the same file whose return annotation names one and
                 closed again in the helper (`logout`, `quit`, `close`): its lifetime is one call  -> scenario `client_per_call`

The loop's call is tied to the helper by name: a function of the same file or an imported one, a method of the same class
(`self.helper()`), or a method called on another object when exactly one class in the repository (tests aside) defines a
method of that name and the name is not a generic one. An async helper is awaited where it is called; one that is gathered
or handed on is not a site. A call kept by key (`if k not in seen: seen[k] = helper(k)`) runs once per distinct key, not
once per item: set aside.
"""

from __future__ import annotations

import ast
import re

from ...discover.base import is_test_path
from .extract import HTTP_VERBS, _canon, _py_loop_kind
from .inloop import HTTP_CLIENTS, SDK_CLIENTS, SDK_METHODS, SDK_NAME, SEQ_VERBS, _dependence, _items_in_code, _names, _walk_body
from .pyclients import Clients

CONNECTIONS = {"aioimaplib.IMAP4_SSL": "imap", "aioimaplib.IMAP4": "imap", "imaplib.IMAP4_SSL": "imap", "imaplib.IMAP4": "imap",
               "smtplib.SMTP": "smtp", "smtplib.SMTP_SSL": "smtp", "aiosmtplib.SMTP": "smtp", "poplib.POP3": "pop3",
               "poplib.POP3_SSL": "pop3", "ftplib.FTP": "ftp", "ftplib.FTP_TLS": "ftp"}
CLOSES = re.compile(r"(?i)^_*(?:\w*_)?(?:logout|quit|close|aclose|disconnect|discard|release)(?:_\w*)?$")
THREADS = {"to_thread", "run_in_executor"}
# names too generic to tie a method call on some object to one helper: `items.append(x)` is not the repository's `append`.
# The methods of the built-in types, and the names the entry-point rules already call ambiguous.
GENERIC = HTTP_VERBS | SEQ_VERBS | set().union(*(dir(t) for t in (list, dict, set, str, bytes, tuple, int, float, object)))


def _generic() -> set[str]:
    global GENERIC
    if "__loaded__" not in GENERIC:
        try:
            from ...discover.origins import load_entry_rules
            GENERIC = GENERIC | set(load_entry_rules().get("common", {}).get("ambiguous", [])) | {"__loaded__"}
        except Exception:       # noqa: BLE001 -- the built-in names still hold
            GENERIC = GENERIC | {"__loaded__"}
    return GENERIC
TRIGGER = re.compile(r"requests|httpx|aiohttp|openai|anthropic|OpenAI|Anthropic|imaplib|smtplib|poplib|ftplib|to_thread|run_in_executor")


def _own(fn):
    return _walk_body(ast.Module(body=fn.body, type_ignores=[]))


def _annotated(node, al) -> str:
    """A connection class a return annotation names ('' for none)."""
    for x in ast.walk(node) if node is not None else ():
        if isinstance(x, ast.Constant) and isinstance(x.value, str):
            try:
                got = _annotated(ast.parse(x.value, mode="eval").body, al)
            except SyntaxError:
                got = ""
            if got:
                return got
        elif isinstance(x, (ast.Name, ast.Attribute)):
            c = _canon(al.resolve(x))
            if c in CONNECTIONS:
                return c
    return ""


class File:
    """One parsed file: its helpers' facts, by function name."""

    def __init__(self, rel: str, src: str, tree, al):
        self.rel, self.src, self.tree, self.al = rel, src, tree, al
        self.cl = Clients(tree, al, set(HTTP_CLIENTS) | set(SDK_CLIENTS) | set(CONNECTIONS), _canon)
        self.defs: dict[str, list] = {}         # name -> [(class name or '', def)]
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                cls = self.cl.parents.get(n)
                self.defs.setdefault(n.name, []).append((cls.name if isinstance(cls, ast.ClassDef) else "", n))
        self._facts: dict = {}

    def returns(self, callee, fn) -> str:
        """The connection class a same-file callee's return annotation names: `self.m(...)`, `Class.m(...)`, `f(...)`."""
        name = callee.attr if isinstance(callee, ast.Attribute) else callee.id if isinstance(callee, ast.Name) else ""
        cls = self.cl.class_of(fn)
        for owner, d in self.defs.get(name, []):
            if isinstance(callee, ast.Name) and owner:
                continue
            if isinstance(callee, ast.Attribute) and isinstance(callee.value, ast.Name) and callee.value.id == "self" and \
                    (cls is None or owner != cls.name):
                continue
            got = _annotated(d.returns, self.al)
            if got:
                return got
        return ""

    def fact(self, fn) -> dict | None:
        if fn not in self._facts:
            self._facts[fn] = self._call(fn) or self._connection(fn)
        return self._facts[fn]

    def _call(self, fn) -> dict | None:
        is_async = isinstance(fn, ast.AsyncFunctionDef)
        for n in _own(fn):
            if not isinstance(n, ast.Call) or not isinstance(n.func, (ast.Attribute, ast.Name)):
                continue
            awaited = isinstance(self.cl.parents.get(n), ast.Await)
            last = n.func.attr if isinstance(n.func, ast.Attribute) else n.func.id
            if last in THREADS and awaited:
                arg = next((a for a in n.args if isinstance(a, ast.Attribute)), None)
                if arg is None:
                    continue
                if arg.attr == "execute" and any(isinstance(x, ast.Call) for x in ast.walk(arg.value)):
                    return {"what": "call", "call": "a Google API request (.execute) in a thread", "lib": "googleapiclient", "verb": "unknown",
                            "sdk": "", "line": n.lineno}
                c = self.cl.resolve(arg.value, fn)
                if c in HTTP_CLIENTS and arg.attr in SEQ_VERBS:
                    return {"what": "call", "call": f"{c}.{arg.attr}", "lib": HTTP_CLIENTS[c], "verb": arg.attr, "sdk": "", "line": n.lineno}
                continue
            if not isinstance(n.func, ast.Attribute):
                continue
            parts, head = [], n.func
            while isinstance(head, ast.Attribute):
                parts.append(head.attr)
                head = head.value
            parts.reverse()
            sdk = next((k for k in SDK_METHODS if tuple(parts[-len(k):]) == k and len(parts) >= len(k)), None)
            got = None
            if sdk:
                recv = n.func
                for _ in sdk:
                    recv = recv.value
                c = self.cl.resolve(recv, fn)
                if c in SDK_CLIENTS or (not c and SDK_NAME.search(ast.unparse(recv))):
                    lib = SDK_CLIENTS.get(c) or ("anthropic" if "anthropic" in ast.unparse(recv).lower() else "openai")
                    got = {"call": f"{lib}.{'.'.join(sdk)}", "lib": lib, "verb": "post", "sdk": SDK_METHODS[sdk]}
            elif last in SEQ_VERBS:
                c = self.cl.resolve(n.func.value, fn)
                mod = _canon(self.al.resolve(n.func))
                if c in HTTP_CLIENTS:
                    got = {"call": f"{c}.{last}", "lib": HTTP_CLIENTS[c], "verb": last, "sdk": "http"}
                elif mod.split(".")[0] in ("httpx", "requests") and mod.split(".")[-1] in HTTP_VERBS and mod.count(".") == 1:
                    got = {"call": mod, "lib": mod.split(".")[0], "verb": mod.split(".")[-1], "sdk": "http"}
            if got is None or (got["lib"] in ("httpx", "aiohttp", "openai", "anthropic") and is_async and not awaited
                               and not isinstance(self.cl.parents.get(n), ast.withitem)):
                continue
            return {"what": "call", **got, "line": n.lineno}
        return None

    def _connection(self, fn) -> dict | None:
        opened: dict[str, tuple[str, int, bool]] = {}      # variable -> (class, line, scoped by a with)
        nodes = list(_own(fn))
        for n in nodes:
            pairs = []
            if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
                pairs.append((n.targets[0].id, n.value, False))
            elif isinstance(n, ast.withitem) and isinstance(n.optional_vars, ast.Name):
                pairs.append((n.optional_vars.id, n.context_expr, True))
            for var, value, scoped in pairs:
                v = value.value if isinstance(value, ast.Await) else value
                if not isinstance(v, ast.Call):
                    continue
                c = _canon(self.al.resolve(v.func))
                if c in CONNECTIONS:
                    opened[var] = (c, n.lineno if hasattr(n, "lineno") else v.lineno, True)       # built here: its own
                else:
                    c = self.returns(v.func, fn)
                    if c:
                        opened[var] = (c, v.lineno, scoped)
        for var, (c, line, scoped) in opened.items():
            kept = any(isinstance(n, ast.Return) and isinstance(n.value, ast.Name) and n.value.id == var for n in nodes) or \
                any(isinstance(n, ast.Assign) and isinstance(n.value, ast.Name) and n.value.id == var and
                    any(isinstance(t, ast.Attribute) for t in n.targets) for n in nodes)
            if kept:
                continue            # returned or stored: a factory or a cached connection, not one per call
            closed = scoped or any(
                isinstance(n, ast.Call) and (
                    (isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) and n.func.value.id == var and CLOSES.match(n.func.attr))
                    or (CLOSES.match(ast.unparse(n.func).split(".")[-1]) and any(isinstance(a, ast.Name) and a.id == var for a in n.args)))
                for n in nodes)
            if closed:
                return {"what": "connection", "call": c, "lib": CONNECTIONS[c], "line": line}
        return None


def py_onehop_sites(parsed: list[tuple], tree_of=None) -> list[dict]:
    """`parsed`: [(rel, src, tree, aliases)] of every Python file read, or [(rel, src)] with `tree_of(rel)` -> (tree, aliases)
    (parsed only when a file's results are not kept in the per-file cache).

    Three per-file parts, each kept per file (filecache.py): a file's helpers with what they do (from the file alone), the
    method names its classes define (from the file alone), and the loop calls that reach a helper (from the file and the
    helpers of the names it calls: their part of the repository's table is in the key)."""
    from ... import filecache
    if tree_of is None:
        got = {rel: (tree, al) for rel, _, tree, al in parsed}
        parsed = [(rel, src) for rel, src, _, _ in parsed]
        tree_of = got.__getitem__
    generic = _generic()
    by_name: dict[str, list] = {}           # helper name -> [(file, class name, def line, def column, async, fact)]
    for rel, src in parsed:
        if not TRIGGER.search(src) or is_test_path(rel):
            continue
        for name, owner, line, col, is_async, fact in filecache.cached("calls.onehop.helpers", rel, src,
                                                                       lambda rel=rel, src=src: _helpers(rel, src, *tree_of(rel))):
            by_name.setdefault(name, []).append((rel, owner, line, col, is_async, fact))
    if not by_name:
        return []
    methods: dict[str, int] = {}            # how many classes define a method of each helper's name
    for rel, src in parsed:
        if not is_test_path(rel):
            for name in filecache.cached("calls.onehop.methods", rel, src, lambda rel=rel: _method_names(tree_of(rel)[0])):
                if name in by_name:
                    methods[name] = methods.get(name, 0) + 1
    out: list[dict] = []
    for rel, src in parsed:
        names = sorted(name for name in by_name if name in src)
        if not names:
            continue
        table = {name: [list(by_name[name]), methods.get(name, 0), name in generic] for name in names}
        out.extend(filecache.cached("calls.onehop.calls", rel, src,
                                    lambda rel=rel, src=src, table=table: _loop_calls(rel, src, *tree_of(rel), table), extra=table))
    return out


def _helpers(rel: str, src: str, tree, al) -> list[list]:
    """[name, class name or '', def line, def column, async, fact] of each function of the file whose body makes an outbound
    call or opens a connection, in the order the file defines them."""
    f = File(rel, src, tree, al)
    out = []
    for name, defs in f.defs.items():
        for owner, d in defs:
            fact = f.fact(d)
            if fact:
                out.append([name, owner, d.lineno, d.col_offset, isinstance(d, ast.AsyncFunctionDef), fact])
    return out


def _method_names(tree) -> list[str]:
    """The name of each method of each class of the file (once per class that defines it)."""
    return [d.name for c in (x for x in ast.walk(tree) if isinstance(x, ast.ClassDef)) for d in c.body
            if isinstance(d, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _loop_calls(rel: str, src: str, tree, al, table: dict) -> list[dict]:
    """The sites of one file: a loop's call of a helper (`table`: name -> [the helpers of that name, how many classes define
    a method of it, whether it is too generic a name])."""
    out: list[dict] = []
    cl = Clients(tree, al, set(), _canon)
    imported = {a.asname or a.name for x in ast.walk(tree) if isinstance(x, ast.ImportFrom) for a in x.names}
    lines = src.splitlines()
    seen: set = set()
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call) or not isinstance(n.func, (ast.Attribute, ast.Name)):
            continue
        name = n.func.attr if isinstance(n.func, ast.Attribute) else n.func.id
        if name not in table:
            continue
        fn, loop = None, None
        for a in cl.chain(n):
            if isinstance(a, (ast.Lambda, ast.ClassDef)) and fn is None:
                break
            if isinstance(a, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn = a
                break
            if loop is None and isinstance(a, (ast.For, ast.AsyncFor, ast.While, ast.ListComp)):
                loop = a
        if fn is None or loop is None:
            continue
        cls = cl.class_of(fn)
        hits, n_methods, too_generic = table[name]
        if isinstance(n.func, ast.Name):         # a function of this file, else the one function of that name it imports
            here = [h for h in hits if not h[1] and h[0] == rel]
            hits = here or ([h for h in hits if not h[1]] if name in imported else [])
        elif isinstance(n.func.value, ast.Name) and n.func.value.id == "self":
            hits = [h for h in hits if h[0] == rel and cls is not None and h[1] == cls.name]
        else:
            hits = [h for h in hits if h[1]] if n_methods == 1 and not too_generic else []
        hits = [h for h in hits if not (h[0] == rel and h[2] == fn.lineno and h[3] == fn.col_offset)]       # not the function itself
        if len(hits) != 1:
            continue
        hf_rel, owner, d_line, _col, d_async, fact = hits[0]
        awaited = isinstance(cl.parents.get(n), ast.Await)
        if d_async != awaited or (id(loop), name) in seen:
            continue            # an async helper not awaited here is gathered or handed on
        seen.add((id(loop), name))
        aside = ""
        st = next((a for a in cl.chain(n) if isinstance(a, ast.stmt)), None)
        guard = cl.parents.get(st)
        if isinstance(st, ast.Assign) and isinstance(st.targets[0], ast.Subscript) and isinstance(guard, ast.If) and \
                isinstance(guard.test, ast.Compare) and isinstance(guard.test.ops[0], ast.NotIn):
            aside = "kept by key in the loop: one call per distinct key, not per item"
        lk = "each" if isinstance(loop, ast.ListComp) else _py_loop_kind(loop)
        if aside:
            pass
        elif isinstance(loop, ast.While) or lk == "retry":
            aside = "a retry, poll or pagination loop"
        elif isinstance(loop, ast.AsyncFor):
            aside = "a loop over a stream (items arrive one by one)"
        if isinstance(loop, ast.ListComp):
            targets = set().union(*[_names(g.target) for g in loop.generators])
            body, it = list(_walk_body(loop.elt)), loop.generators[0].iter
        elif isinstance(loop, (ast.For, ast.AsyncFor)):
            targets, body, it = _names(loop.target), list(_walk_body(ast.Module(body=loop.body, type_ignores=[]))), loop.iter
        else:
            targets, body, it = set(), [], None
        ln = n.lineno
        code = lines[ln - 1].strip()[:160] if 0 < ln <= len(lines) else ""
        sym = f"{cls.name}.{fn.name}" if cls is not None else fn.name
        helper = {"name": f"{owner}.{name}" if owner else name, "file": hf_rel, "line": d_line, "at": fact["line"]}
        base = {"file": rel, "line": ln, "end_line": getattr(n, "end_lineno", ln) or ln, "language": "python", "runtime": "python",
                "symbol": sym, "code": code, "in_async": isinstance(fn, ast.AsyncFunctionDef), "function": fn.name, "in_function": True,
                "lib": fact["lib"], "call": fact["call"], "helper": helper, "kwargs": {}, "dynamic": []}
        if fact["what"] == "connection":
            out.append({**base, "scenario": "client_per_call", "text": f"client_per_call:{fact['call']}:{code}", "replay": False,
                        "loop": "retry" if aside else "each", "aside": aside, "service": None, "on_purpose": ""})
            continue
        why = "" if aside else _dependence(n, body, targets, fact["lib"], fact["verb"], fact["sdk"] or "http")
        out.append({**base, "scenario": "calls_in_loop", "text": f"calls_in_loop:{fact['call']}:{code}", "verb": fact["verb"],
                    "sdk": fact["sdk"], "mode": "await" if base["in_async"] else "sync", "batch": False,
                    "independent": not why, "dependent_why": why, "items_code": _items_in_code(it) if it is not None else None,
                    "loop_line": getattr(loop, "lineno", ln), "loop": "each" if not aside else "retry", "aside": aside, "replay": True})
    return out
