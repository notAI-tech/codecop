"""Where each call site runs from, and what kind of code it lives in.

Built after the language extractors: a function index and a by-name call graph
per language (tree-sitter), entry points from `rules/entry_points.toml`, then a
breadth-first walk from each site's enclosing function up through its callers.

Precision comes first: a call is only followed when the receiver, the imports or
a unique name say which definition it is. A site with no origin is the honest
answer when the chain cannot be seen statically.
"""

from __future__ import annotations

import bisect
import functools
import os
import re
import sys
import time
import tomllib
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, fields, replace
from importlib import resources
from pathlib import Path

from tree_sitter import Language, Node, Parser, Query, QueryCursor

from .base import READ, is_test_path

@dataclass
class Settings:
    """The limits of origin tracing. Every one is a setting: `[discover.origins]` in codecop.toml can override it
    through `discover(..., settings=...)` -> `origins.annotate(..., settings=...)`, or `origins.SETTINGS` can be
    changed for the process. The defaults are generous; lowering one trades origins for time."""

    max_depth: int = 10             # caller hops walked up from a site
    max_nodes: int = 4000           # functions visited per site before the walk stops
    max_origins: int = 5            # origins listed per site (`origin_count` always has the full number)
    max_implementations: int = 40   # Go: implementations of an interface followed from one call through it
    max_overrides: int = 12         # Java: definitions of a method followed in a class, its ancestors and descendants
    max_abstract_overrides: int = 4  # Python: implementations followed from `self.m()` where m is abstract in the class;
    #                                  the calls kind takes an entry point as reaching a site through that few (one such hop)

    @classmethod
    def of(cls, value: "Settings | dict | None") -> "Settings":
        """A Settings from None (the module's SETTINGS), a Settings, or a mapping of some of its fields."""
        if value is None:
            return SETTINGS
        if isinstance(value, cls):
            return value
        known = {f.name for f in fields(cls)}
        return replace(SETTINGS, **{k: int(v) for k, v in dict(value).items() if k in known and v is not None})


SETTINGS = Settings()
DEBUG = bool(os.environ.get("CODECOP_ORIGINS_DEBUG"))     # re-raise instead of counting an internal error
RECORD_PATHS = bool(os.environ.get("CODECOP_ORIGINS_PATHS"))   # debugging: each origin lists the functions on its path
KEEP_CALLS = False      # debugging: keep each function's raw call list after linking
KEEP_GRAPH = False      # the architecture map: keep the last annotate's call graph in GRAPH (archmap/tie.py traces with it)
GRAPH = None
TEST_KINDS = {"test"}
JOB_KINDS = {"workflow", "activity", "job", "consumer"}
KIND_ORDER = {"http": 0, "workflow": 1, "activity": 2, "consumer": 3, "job": 4, "main": 5, "cli": 6, "test": 7}
HTTP_VERBS = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS", "ANY", "WS", "TRACE", "CONNECT"}


_dirname = functools.lru_cache(maxsize=None)(os.path.dirname)      # called per candidate while linking


def load_entry_rules() -> dict:
    return tomllib.loads(resources.files("codecop.rules").joinpath("entry_points.toml").read_text())


# --------------------------------------------------------------------------- model

class Fn:
    """One function or method definition (or a handler written inline as a closure)."""

    __slots__ = ("id", "file", "lang", "name", "symbol", "container", "start", "end", "sb", "eb", "method",
                 "nparams", "lex", "loop", "test", "calls", "inline", "module", "extra", "abstract")

    def __init__(self, file: str, lang: str, name: str, symbol: str, container: str, node_or_range, *,
                 method: bool = False, nparams: int = -1, test: bool = False, inline: bool = False, module: bool = False):
        self.id = -1
        self.file, self.lang, self.name, self.symbol, self.container = file, lang, name, symbol, container
        if isinstance(node_or_range, tuple):
            self.sb, self.eb, self.start, self.end = node_or_range
        else:
            n = node_or_range
            self.sb, self.eb, self.start, self.end = n.start_byte, n.end_byte, n.start_point[0] + 1, n.end_point[0] + 1
        self.method, self.nparams, self.test, self.inline, self.module = method, nparams, test, inline, module
        self.lex: Fn | None = None      # lexically enclosing function
        self.loop = False               # body holds an unbounded loop
        self.calls: list[tuple] = []    # (kind 'c'|'r', name, qualifier, line, nargs)
        self.extra = None               # language-specific (Go/Java variable types)
        self.abstract = False           # declared without a body (an interface method): never an implementation


class Entry:
    __slots__ = ("kind", "name", "file", "line", "targets", "pending", "decl", "path", "method", "loop_only",
                 "structs", "tag", "each", "only", "view")

    def __init__(self, kind: str, name: str, file: str, line: int, *, targets=None, pending=None, decl: Fn | None = None,
                 path: str | None = None, method: str = "", loop_only: bool = False, structs: bool = False):
        self.kind, self.name, self.file, self.line = kind, name, file, line
        self.targets: list[Fn] = list(targets or [])
        self.pending: list[tuple[Fn, tuple]] = list(pending or [])   # (context function, call) resolved after parsing
        self.decl = decl                # function that declares the route (for nest prefixes)
        self.path, self.method = path, method
        self.loop_only, self.structs = loop_only, structs
        self.tag = ""
        self.each = ""                  # "method" | "verb": one entry point per target (a gRPC service, a class view)
        self.only = None                # with `each`: a callable giving the method names that are entry points, or None
        self.view = None                # Python: (file, class) of the view class this entry point is a method of


def _t(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


_STR = r'''(?:[rRbBfFuU]{0,2}"(?:[^"\\\n]|\\.)*"|[rRbBfFuU]{0,2}'(?:[^'\\\n]|\\.)*'|`[^`]*`)'''
_STR_RE = re.compile(_STR)
_TERM = re.compile(r"\s*(" + _STR + r"|[A-Za-z_][\w.:]*)\s*(\+|$)")
_VERB_WORD = re.compile(r"\b(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS|ANY|get|post|put|delete|patch|head|options)\b")


def _unquote(lit: str) -> str:
    lit = lit.lstrip("rRbBfFuU")
    if lit[:3] in ('"""', "'''") and len(lit) >= 6:
        return lit[3:-3]
    return lit[1:-1]


class Consts:
    """String constants by name, for route paths written as `PREFIX + "/x"` or `SOME_PATH`."""

    PATTERNS = {
        "python": re.compile(rb"(?m)^[ \t]*([A-Za-z_]\w*)[ \t]*(?::[ \t]*[\w\[\], .]+)?=[ \t]*((?:[rf]?\"[^\"\n]*\"|[rf]?'[^'\n]*'|[A-Za-z_][\w.]*)(?:[ \t]*\+[ \t]*(?:[rf]?\"[^\"\n]*\"|[rf]?'[^'\n]*'|[A-Za-z_][\w.]*))*)[ \t]*$"),
        "go": re.compile(rb"(?m)^[ \t]*(?:const[ \t]+|var[ \t]+)?([A-Za-z_]\w*)(?:[ \t]+string)?[ \t]*:?=[ \t]*((?:\"[^\"\n]*\"|`[^`\n]*`|[A-Za-z_][\w.]*)(?:[ \t]*\+[ \t]*(?:\"[^\"\n]*\"|`[^`\n]*`|[A-Za-z_][\w.]*))*)[ \t]*$"),
        "rust": re.compile(rb"(?:const|static)\s+([A-Za-z_]\w*)\s*:\s*&\s*(?:'static\s+)?str\s*=\s*(\"(?:[^\"\\\n]|\\.)*\")\s*;"),
        "java": re.compile(rb"String\s+([A-Za-z_]\w*)\s*=\s*((?:\"[^\"\n]*\"|[A-Za-z_][\w.]*)(?:\s*\+\s*(?:\"[^\"\n]*\"|[A-Za-z_][\w.]*))*)\s*;"),
    }

    def __init__(self):
        self.by_name: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
        self.importers: dict[str, object] = {}     # language -> (file, name) -> (file, name) through an import alias

    def scan(self, lang: str, rel: str, src: bytes) -> None:
        if lang not in self.PATTERNS:
            return
        for m in self.PATTERNS[lang].finditer(src):
            expr = m.group(2)
            if b'"' not in expr and b"'" not in expr and b"`" not in expr:
                continue
            self.by_name[(lang, m.group(1).decode())].append((rel, expr.decode("utf-8", "replace")))

    def lookup(self, lang: str, rel: str, name: str) -> tuple[str, str] | None:
        cands = self.by_name.get((lang, name), [])
        same = [c for c in cands if c[0] == rel]
        if same:
            return same[-1] if len({c[1] for c in same}) == 1 else None
        via = self.importers.get(lang)
        if via is not None:                 # `from mod import PATH as OTHER_PATH`
            src = via(rel, name)
            if src is not None:
                hit = [c for c in self.by_name.get((lang, src[1]), []) if c[0] == src[0]]
                if hit:
                    return hit[-1]
        if not cands:
            return None
        d = os.path.dirname(rel)
        near = [c for c in cands if os.path.dirname(c[0]) == d]
        if near and len({c[1] for c in near}) == 1:
            return near[0]
        return cands[0] if len({c[1] for c in cands}) == 1 else None

    def eval(self, lang: str, rel: str, text: str, depth: int = 0, unknown=()) -> tuple[str, bool]:
        """Value of a string expression; unknown parts become `…`. Returns (value, fully resolved).
        `unknown`: names that are parameters of the enclosing function, never a constant of that name elsewhere."""
        text = text.strip()
        out, ok, pos = [], True, 0
        while pos < len(text):
            m = _TERM.match(text, pos)
            if not m:
                return ("".join(out) + "…", False) if out else ("…", False)
            term = m.group(1)
            if term[0] in "\"'`" or (len(term) > 1 and term[1] in "\"'") or (len(term) > 2 and term[2] in "\"'"):
                out.append(_unquote(term))
            else:
                hit = self.lookup(lang, rel, re.split(r"\.|::", term)[-1]) if depth < 4 and term not in unknown else None
                if hit is None:
                    out.append("…")
                    ok = False
                else:
                    value, sub_ok = self.eval(lang, hit[0], hit[1], depth + 1)
                    out.append(value)
                    ok = ok and sub_ok
            pos = m.end()
        value = "".join(out)
        return re.sub(r"…+", "…", value), ok


def _join_path(prefix: str, path: str) -> str:
    if not prefix:
        return path
    if not path:
        return prefix
    return prefix.rstrip("/") + "/" + path.lstrip("/")


_ROUTE_REGEX = re.compile(r"\(\?P<|^\^|\$$|\\[dwWsS.\-/]|\[\^/\]|\(\?:")


def _readable_route(path: str) -> str:
    """A route written as a regular expression (Django `re_path` / `url`, Tornado, Sentry), as a route with
    named parameters: `^(?P<org>[^/]+)/issues/(?P<id>\\d+)/$` -> `/{org}/issues/{id}/`. A group without a name
    becomes `{}`; an optional trailing slash is dropped. A path that is not a regular expression is returned as is."""
    if not _ROUTE_REGEX.search(path):
        return path
    out, i, n = [], 0, len(path)
    while i < n:
        c = path[i]
        if c == "(":
            depth, j, in_class = 1, i + 1, False
            while j < n and depth:
                ch = path[j]
                if ch == "\\":
                    j += 1
                elif in_class:
                    in_class = ch != "]"
                elif ch == "[":
                    in_class = True
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                j += 1
            group = path[i + 1:j - 1] if not depth else path[i + 1:]
            m = re.match(r"\?P<(\w+)>", group)
            if m:
                out.append("{" + m.group(1) + "}")
            elif group.startswith("?:") and "|" not in group and not re.search(r"[\[\\(.*+]", group[2:]):
                out.append(group[2:])                       # (?:literal)
            else:
                out.append("{}")
            i = j
            if i < n and path[i] in "?*+":                  # an optional group: the parameter may be absent
                i += 1
            continue
        if c == "\\" and i + 1 < n:
            nxt = path[i + 1]
            out.append("{}" if nxt in "dwWsS" else nxt)
            i += 2
            if nxt in "dwWsS" and i < n and path[i] in "+*?":
                i += 1
            continue
        if c == "[":                                        # a character class outside a group: one unnamed part
            j = path.find("]", i + 2)
            j = n if j < 0 else j + 1
            if j < n and path[j] in "+*?":
                j += 1
            out.append("{}")
            i = j
            continue
        if c in "^$":
            i += 1
            continue
        if c == "?" and out and out[-1] == "/":             # `/?`: the slash is optional
            out.pop()
            i += 1
            continue
        out.append(c)
        i += 1
    text = re.sub(r"(?:\{\})+", "{}", "".join(out))
    return text if text.startswith(("/", "…")) or not text else "/" + text


def _http_name(method: str, path: str) -> str:
    path = _readable_route(path.strip())
    first = path.split(" ", 1)
    if len(first) == 2 and first[0] in HTTP_VERBS:
        return path
    return f"{method or 'ANY'} {path or '…'}"


# --------------------------------------------------------------------------- shared language base

class Lang:
    name = ""
    exts: tuple[str, ...] = ()

    def __init__(self, index: "Index", rules: dict):
        self.ix = index
        self.rules = rules
        self.loop_re = re.compile(rules["loop"].encode()) if rules.get("loop") else None
        self.fn_names: set[str] = set()
        self.by_name: dict[str, list[Fn]] = defaultdict(list)
        self._lex_index: dict[tuple[str, bool], tuple[int, dict[tuple[int, str], Fn]]] = {}

    def _compile(self, key: str) -> list[tuple[re.Pattern, dict]]:
        return [(re.compile(r["match"]), r) for r in self.rules.get(key, [])]

    # -- per file --------------------------------------------------------------
    def prescan(self, rel: str, src: bytes) -> None: ...
    def parse(self, rel: str, src: bytes) -> None: ...
    def finish(self) -> None: ...
    def resolve(self, fn: Fn, call: tuple) -> list[Fn]:
        return []

    def add_fn(self, fn: Fn) -> Fn:
        self.ix.add_fn(fn)
        if not fn.module and not fn.inline:
            self.by_name[fn.name].append(fn)
        return fn

    def link(self, rel: str, src: bytes) -> list[Fn]:
        """Sort a file's functions, set lexical parents and loop flags. Returns them sorted."""
        fns = self.ix.by_file.get(rel, [])
        fns.sort(key=lambda f: (f.sb, -f.eb))
        stack: list[Fn] = []
        for f in fns:
            while stack and stack[-1].eb <= f.sb:
                stack.pop()
            f.lex = stack[-1] if stack else None
            stack.append(f)
        self.ix.starts[rel] = [f.sb for f in fns]
        if self.loop_re is not None:
            for m in self.loop_re.finditer(src):
                owner = self.ix.at_byte(rel, m.start())
                if owner is not None and not owner.module:
                    owner.loop = True
        return fns

    def lex_child(self, rel: str, parent: Fn, name: str, *, containers: bool) -> Fn | None:
        """The first function of file `rel` defined directly inside `parent` under this name (closures excluded;
        methods only when `containers`). An index per file, rebuilt when the file gains a function."""
        fns = self.ix.by_file[rel]
        got = self._lex_index.get((rel, containers))
        if got is None or got[0] != len(fns):
            table: dict[tuple[int, str], Fn] = {}
            for g in fns:
                if g.lex is not None and not g.inline and (containers or not g.container):
                    table.setdefault((g.lex.id, g.name), g)
            got = self._lex_index[(rel, containers)] = (len(fns), table)
        return got[1].get((parent.id, name))

    # -- fuzzy by-name resolution, shared -------------------------------------
    def by_unique_name(self, fn: Fn, name: str, nargs: int, *, methods: bool | None = True, same_file_max: int = 3,
                       scope=None, repo_wide: bool = True) -> list[Fn]:
        """A method called on a receiver of unknown type: same file, then the same package, then a repo-wide unique name."""
        cands = self.by_name.get(name)
        if not cands or name in self.ix.ambiguous or len(name) < 4:
            return []
        if methods is not None:
            cands = [c for c in cands if c.method == methods]
        if not fn.test:
            cands = [c for c in cands if not c.test] or []
        if nargs >= 0:
            cands = [c for c in cands if c.nparams < 0 or c.nparams == nargs]
        if not cands:
            return []
        local = [c for c in cands if c.file == fn.file]
        if local:
            got = local if len(local) <= same_file_max else []
        else:
            near = [c for c in cands if scope(c)] if scope is not None else []
            if near:
                got = near if len(near) == 1 else []
            else:
                got = cands if repo_wide and len(cands) == 1 else []
        if got:
            self.ix.by_name = True      # the receiver's type was not known: whoever asked got a match by name
        return got


class Index:
    def __init__(self, root: Path, rules: dict, settings: Settings | None = None):
        self.root = root
        self.rules = rules
        self.settings = settings or SETTINGS
        self.ambiguous = set(rules.get("common", {}).get("ambiguous", []))
        self.fns: list[Fn] = []
        self.by_file: dict[str, list[Fn]] = defaultdict(list)
        self.starts: dict[str, list[int]] = {}
        self.entries: list[Entry] = []
        self.consts = Consts()
        self.nests: list[tuple[Fn, str, tuple]] = []      # (function that nests, prefix, call to the nested router fn)
        self.const_uses: dict[tuple[str, str], set[int]] = defaultdict(set)   # (lang, const name) -> fn ids using it
        self.files_seen: set[str] = set()
        self.errors = 0
        self.fanout: dict[tuple[int, str], int] = {}     # (caller, method) -> implementations, where one was preferred
        self.guessed: dict[tuple[int, int], int] = {}    # (callee, caller) -> implementations, for edges that are guesses
        self.named_only: dict[tuple[int, int], int] = {}    # (callee, caller) -> line: the caller only names the function
        self.framework_edges: dict[tuple[int, int], str] = {}   # (callee, caller) -> why: a call the framework makes, not in the source
        self.by_name = False            # set by a resolution that matched a method by name alone

    def add_fn(self, fn: Fn) -> None:
        fn.id = len(self.fns)
        self.fns.append(fn)
        self.by_file[fn.file].append(fn)

    def at_byte(self, rel: str, pos: int) -> Fn | None:
        fns = self.by_file.get(rel)
        if not fns:
            return None
        i = bisect.bisect_right(self.starts[rel], pos) - 1
        f = fns[i] if i >= 0 else None
        while f is not None and not (f.sb <= pos < f.eb):
            f = f.lex
        return f

    def at_line(self, rel: str, line: int, end_line: int | None = None) -> Fn | None:
        best = None
        for f in self.by_file.get(rel, ()):
            if f.start <= line <= f.end and (best is None or (f.end - f.start) <= (best.end - best.start)):
                best = f
        return best


def _args(node: Node | None) -> tuple[list[Node], dict[str, Node]]:
    """Positional and keyword arguments of a Python / generic argument list."""
    pos, kw = [], {}
    if node is None:
        return pos, kw
    for a in node.named_children:
        if a.type == "keyword_argument":
            k, v = a.child_by_field_name("name"), a.child_by_field_name("value")
            if k is not None and v is not None:
                kw[_t(k)] = v
        elif a.type not in ("comment", "line_comment", "block_comment"):
            pos.append(a)
    return pos, kw


class RuleHit:
    __slots__ = ("kind", "name", "path", "method", "handlers", "rule")


def apply_rule(lang: Lang, rel: str, rule: dict, m: re.Match, pos: list[Node], kw: dict[str, Node],
               chain_text: str = "", default_name: str = "", unknown=()) -> RuleHit | None:
    """Read kind, name and handler arguments of a registration call or decorator from a rule."""
    ev = lambda node: lang.ix.consts.eval(lang.name, rel, _t(node), unknown=unknown)  # noqa: E731
    kind = rule["kind"]
    hit = RuleHit()
    hit.kind, hit.rule, hit.path, hit.method = kind, rule, None, ""
    used: set[int] = set()
    if rule.get("requires") and not re.search(rule["requires"], chain_text):
        return None
    if kind == "http":
        p = rule.get("path", 0)
        path = None
        if isinstance(p, str):          # "$1": the path is group 1 of `match` (`server.com.atproto.x.getY({...})`)
            path = m.group(int(p[1:])) if p[1:].isdigit() and (m.lastindex or 0) >= int(p[1:]) else None
            if path is None:
                return None
            p = -1
        if p == -2:     # auto: the first argument that reads as a path
            for i, a in enumerate(pos[:3]):
                if a.type in ("string", "interpreted_string_literal", "raw_string_literal", "string_literal",
                              "binary_expression", "binary_operator", "concatenated_string"):
                    value, _ = ev(a)
                    if value.startswith(("/", "^", "…/")) or " /" in value[:9]:
                        path, _ = value, used.add(i)
                        break
        elif p >= 0 and p < len(pos):
            a = pos[p]
            if rule.get("path_literal") and a.type not in ("string", "interpreted_string_literal", "raw_string_literal",
                                                             "string_literal", "concatenated_string"):
                return None
            if rule.get("path_text"):       # the argument is a dotted name that is the route (`com.atproto.server.getSession`)
                path = re.sub(r"\s+", "", _t(a)) if a.type in ("member_expression", "attribute", "selector_expression", "scoped_identifier",
                                                               "identifier") else None
            elif a.type in ("identifier", "field_identifier") and (_t(a) in unknown or lang.ix.consts.lookup(lang.name, rel, _t(a)) is None):
                path = None if rule.get("path_regex") else "…"
            else:
                path, _ = ev(a)
            used.add(p)
        if path is None:
            for k in rule.get("path_kwargs", []):
                if k in kw:
                    path, _ = ev(kw[k])
                    break
        if p != -1 and path is None:
            if rule.get("path_regex") or p == -2 or not rule.get("path_optional", True):
                return None
            path = ""
        if rule.get("path_regex") and not re.search(rule["path_regex"], path or ""):
            return None
        spec = rule.get("method", "")
        method = ""
        if spec == "$1":
            method = m.group(1).upper() if m.lastindex else ""
        elif spec.startswith("arg:"):
            i = int(spec[4:])
            if i < len(pos):
                method = "|".join(v.upper() for v in _VERB_WORD.findall(_t(pos[i])))
                used.add(i)
        elif spec.startswith("kw:"):
            node = kw.get(spec[3:])
            if node is not None:
                method = "|".join(dict.fromkeys(v.upper() for v in _VERB_WORD.findall(_t(node))))
        elif spec.startswith("chain:"):
            mm = re.search(r"\." + spec[6:] + r"\(([^)]*)\)", chain_text)
            if mm:
                method = "|".join(dict.fromkeys(v.upper() for v in _VERB_WORD.findall(mm.group(1))))
        else:
            method = spec
        if not method and p == -2:      # add_route("GET", "/x", handler)
            for i, a in enumerate(pos[:3]):
                if i not in used and a.type in ("string", "interpreted_string_literal", "string_literal"):
                    v = _unquote(_t(a)).upper()
                    if v in HTTP_VERBS:
                        method = v
                        used.add(i)
                        break
        hit.path, hit.method = path, method
        hit.name = _http_name(method, path or "") if path is not None else ""
    else:
        name = ""
        n = rule.get("name")
        if n is not None and n < len(pos):
            value, ok = ev(pos[n])
            if pos[n].type not in ("identifier", "selector_expression", "attribute", "call", "call_expression") or ok:
                name = value
                used.add(n)
        if not name:
            for k in rule.get("name_kwargs", []):
                if k in kw:
                    name, _ = ev(kw[k])
                    break
        hit.name = name or default_name
    h = rule.get("handler")
    handlers: list[Node] = []
    if h is not None:
        if h == "last":
            handlers = pos[-1:] if len(pos) - 1 not in used else []
        elif h == -1:
            handlers = [a for i, a in enumerate(pos) if i not in used]
        elif h < len(pos):
            handlers = [pos[h]]
    for k in rule.get("handler_kwargs", []):       # also for a rule that names its handler by keyword only
        if k in kw:
            handlers.append(kw[k])
    hit.handlers = handlers
    return hit


# --------------------------------------------------------------------------- Python

_PY_CALL_ATTR = re.compile(rb"\)\.([A-Za-z_]\w*)[ \t]*(?:#[^\n]*)?\r?$", re.M)
# annotations that say nothing about the class of a value
_PY_NOT_A_CLASS = {"Any", "Optional", "Union", "Callable", "Awaitable", "Coroutine", "Dict", "List", "Set", "Tuple", "Type",
                   "Sequence", "Mapping", "MutableMapping", "Iterable", "Iterator", "Generator", "Protocol", "Literal",
                   "Final", "ClassVar", "Self", "T", "None"}
_PY_WRAPPED = re.compile(r"^(?:Optional|Annotated)\[\s*([\w.]+).*$")
_PY_DOTTED = re.compile(r"[A-Za-z_][\w.]*")
_PY_RETURN = re.compile(rb"(?m)^[ \t]+return[ \t]+(?:await[ \t]+)?([A-Za-z_][\w.]*)[ \t]*(?:(\()|(?=[ \t]*(?:#[^\n]*)?\r?$))")
_MAIN_FIRST = re.compile(rb"(?m)^[ \t]+(?!#)(\S[^\n]*?)[ \t]*\r?$")       # the first statement of a `__main__` block
# `main()`, `raise SystemExit(main())`, `sys.exit(cli())`, `asyncio.run(_main())`, `app.run(...)`: a program's start
_MAIN_CALL = re.compile(rb"(?:(?:raise\s+SystemExit|sys\.exit|exit)\(\s*)?(?:asyncio\.run\(\s*)?[A-Za-z_][\w.]*\([^'\"]*\)\s*\)*")
_PY_GLOBAL = re.compile(rb"(?m)^[ \t]+global[ \t]+([\w \t,]+)")


def _globals(body: bytes) -> set[str]:
    """Names a function body declares `global`."""
    return {n.strip() for m in _PY_GLOBAL.finditer(body) for n in m.group(1).decode().split(",") if n.strip()}


_DISPATCH_NAME = r"[\w.:/-]+"


def _py_built_from(src: bytes, var: str, pattern: str) -> bool:
    """`var = FastMCP("x")` at the start of a line of this file: the variable is built from a class that matches."""
    m = re.search(rb"(?m)^" + re.escape(var).encode() + rb"[ \t]*(?::[^=\n]+)?=[ \t]*([\w.]+)\(", src)
    return bool(m and re.search(pattern, m.group(1).decode()))


def _py_dispatch(rel: str, node: Node, fn: Fn, method: str, src: bytes) -> list[Entry]:
    """The entry points of a function that hands each request on by its first parameter: one per name it compares the
    parameter with (the first function called in that branch), or per key of a module-level mapping it indexes."""
    text = _t(node)
    pm = re.search(r"def\s+\w+\s*\(\s*(?:self\s*,\s*)?(\w+)", text)
    if not pm:
        return []
    p, line0 = re.escape(pm.group(1)), node.start_point[0] + 1
    out: list[Entry] = []

    def entry(name: str, callee: str, line: int) -> None:
        qual, _, last = callee.rpartition(".")
        out.append(Entry("http", f"{method} {name}", rel, line, pending=[(fn, ("r", last, qual, line, -1))], method=method))

    branches = list(re.finditer(rf"(?m)^([ \t]+)(?:(?:el)?if\s+{p}\s*==|case)\s*([\"'])({_DISPATCH_NAME})\2\s*:", text))
    for i, b in enumerate(branches):
        block = text[b.end(): branches[i + 1].start() if i + 1 < len(branches) else len(text)].split("\n")
        kept = block[:1]
        for ln in block[1:]:
            if ln.strip() and len(ln) - len(ln.lstrip()) <= len(b.group(1)):
                break
            kept.append(ln)
        call = re.search(r"(?:\bawait\s+|\breturn\s+|=\s*)(?:await\s+)?((?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*)\s*\(", "\n".join(kept))
        if call:
            entry(b.group(3), call.group(1), line0 + text.count("\n", 0, b.start() + 1))
    if out:
        return out
    mm = re.search(rf"\b([A-Za-z_]\w*)\s*(?:\[\s*{p}\s*\]|\.get\(\s*{p}\s*[,)])", text)
    table = re.search(rb"(?m)^" + mm.group(1).encode() + rb"[ \t]*(?::[^=\n]+)?=[ \t]*\{", src) if mm else None
    if table:
        body = src[table.end(): table.end() + 20000].decode("utf-8", "replace")
        body = body[: body.find("\n}") if "\n}" in body else len(body)]
        at = src.count(b"\n", 0, table.start()) + 1
        for kv in re.finditer(rf"([\"'])({_DISPATCH_NAME})\1\s*:\s*((?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*)\s*(?=,|$)", body, re.M):
            entry(kv.group(2), kv.group(3), at + body.count("\n", 0, kv.start()))
    return out


class Python(Lang):
    name = "python"

    def __init__(self, index, rules):
        super().__init__(index, rules)
        import tree_sitter_python
        self.language = Language(tree_sitter_python.language())
        self.parser = Parser(self.language)
        self.q = Query(self.language, """
            (function_definition) @func
            (class_definition) @class
            (call) @call
            (import_statement) @imp
            (import_from_statement) @imp
            (list (identifier) @ref)
            (tuple (identifier) @ref)
            (pair value: (identifier) @ref)
            (assignment left: (identifier) right: (identifier) @ref)
        """)
        self.dec_rules = self._compile("decorator")
        self.dep_aliases: set[str] = set()
        self.super_kw: dict[tuple[str, str], dict[str, str]] = {}
        self.dec_pre = re.compile("|".join(f"(?:{r['match']})" for r in rules.get("decorator", [])) or r"\b\B")
        # class rules: methods of a class are entry points by their name (and the names of the class's bases)
        self.class_rules = [(re.compile(r["methods"]), re.compile(r["bases"]) if r.get("bases") else None, r)
                            for r in rules.get("class", [])]
        views = rules.get("views", {})
        self.view_factories = set(views.get("factory", []))                 # `View.as_view()`
        self.view_verbs = {v: v.upper() for v in views.get("verbs", [])}    # method name -> HTTP method
        self.view_actions = dict(views.get("actions", {}))                  # DRF viewset action -> HTTP method
        self.view_action_decorator = re.compile(views.get("action_decorator", r"\b\B"))
        self.viewset_bases = re.compile(views.get("viewset_bases", r"\b\B"))
        self.action_fns: set[int] = set()                                   # methods under such a decorator
        # actions a framework base class brings when the repository's class does not define them (DRF ModelViewSet)
        self.view_provided = {k: list(v) for k, v in (views.get("provided") or {}).items()}
        self._implicit: dict[tuple[str, str, str], Fn] = {}                 # (file, class, action) -> stand-in for the inherited method
        # helper classes a framework runs inside a view (`serializer_class = X`): [[python.framework]] rules
        self.framework_rules = [dict(r, _reads=re.compile(r.get("reads", r"\b\B")), _writes=re.compile(r.get("writes", r"\b\B")),
                                     _write_actions=re.compile(r.get("write_actions", r"\b\B")), _never=re.compile(r.get("never", r"\b\B")))
                                for r in rules.get("framework", [])]
        self.helper_attrs = {a for r in self.framework_rules for a in r.get("attrs", [])}
        self.helper_methods = {m for r in self.framework_rules for m in r.get("methods", [])}
        self.class_helpers: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)   # (file, class) -> (attr or method, class named)
        self.class_strs: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)   # (file, class) -> NAME -> first string
        self.attr_fn: dict[tuple[str, str, str], Fn] = {}   # (file, class, attribute) -> the method that assigns it
        self.call_rules = self._compile("call")
        self.call_pre = re.compile("|".join(f"(?:{r['match']})" for r in rules.get("call", [])) or r"\b\B")
        self.service_main = re.compile(rules.get("service_main", r"\b\B").encode())
        # settings that list functions by dotted path (`"context_processors": [...]`): the key, its list, the rule
        self.settings_lists = [(r["key"].encode(), re.compile(rb"[\"']" + re.escape(r["key"].encode()) + rb"[\"']\s*[:=]\s*[\[(]([^\])]*)[\])]"), r)
                               for r in rules.get("setting", [])]
        tests = rules.get("tests", {})
        self.test_fn = re.compile(tests.get("function", "^test"))
        self.test_cls = re.compile(tests.get("class", "^Test"))
        self.tails: dict[str, list[str]] = defaultdict(list)       # dotted module tail -> files
        self.imports: dict[str, dict[str, tuple[str, str | None, int]]] = {}   # file -> name -> (module, attr, level)
        self.stars: dict[str, list[tuple[str, int]]] = defaultdict(list)
        self.top: dict[str, dict[str, Fn]] = defaultdict(dict)     # file -> top-level function name -> Fn
        self.classes: dict[str, dict[str, dict]] = defaultdict(dict)   # file -> class -> {"methods": {}, "bases": []}
        self.modfn: dict[str, Fn] = {}
        self.main_files: dict[str, tuple[int, bool]] = {}
        self.main_inline: set[str] = set()     # files whose `__main__` block is not a single call of a function
        self.imported_files: set[str] = set()
        self._mod_cache: dict[tuple[str, str, int], str | None] = {}
        self.prefixes: dict[tuple[str, str], str] = {}             # (file, router variable) -> path prefix
        self.mounts: list[tuple[str, str, str, str, bool]] = []           # (file, parent variable, child reference, prefix)
        self.routed: list[tuple[Entry, str, str]] = []              # decorator routes: (entry, file, router variable)
        self.instances: dict[str, dict[str, str]] = defaultdict(dict)          # file -> module variable -> class or "call:f"
        self.attrs: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)  # (file, class) -> self attribute -> same
        self.subclasses: dict[str, list[tuple[str, str]]] = defaultdict(list)  # base class name -> (file, class)
        self._class_homes: dict | None = None      # class name -> [(file, class info)], built when first asked
        self._nesting = 0
        index.consts.importers["python"] = self._const_source

    DEF_RE = re.compile(rb"(?m)^[ \t]*(?:async[ \t]+)?def[ \t]+(\w+)")
    # `store = UserStore(...)`, `self.repo: Repo = make()`, `db = get_db()`: what a name holds
    ASSIGN_RE = re.compile(rb"(?m)^([ \t]*)(self\.)?([A-Za-z_]\w*)[ \t]*(?::[ \t]*\"?([A-Za-z_][\w.]*)\"?[ \t]*)?=[ \t]*"
                           rb"(?:await[ \t]+)?([A-Za-z_][\w.]*)\(")
    SELF_PARAM_RE = re.compile(rb"(?m)^[ \t]+self\.([A-Za-z_]\w*)[ \t]*(?::[ \t]*\"?([A-Za-z_][\w.]*)\"?[ \t]*)?=[ \t]*([A-Za-z_]\w*)[ \t]*(?:#[^\n]*)?\r?$")
    MAIN_RE = re.compile(rb"(?m)^if[ \t]+__name__[ \t]*==[ \t]*[\"']__main__[\"'][ \t]*:")
    # FastAPI: `CurrentUser = Annotated[User, Depends(get_current_user)]`, the dependency a parameter type stands for
    DEP_ALIAS_RE = re.compile(rb"(?m)^(\w+)[ \t]*(?::[^=\n]+)?=[ \t]*Annotated\[(?:[^\n]|\n[ \t\])])*?\b(?:Depends|Security)\(")
    # `super().__init__(crud_model=UserRepository, model=User)`: the classes a subclass hands its generic base
    SUPER_KW_RE = re.compile(rb"super\(\)\.__init__\(((?:[^()]|\([^()]*\))*)\)")
    PREFIX_RE = re.compile(rb"(?m)^[ \t]*(\w+)[ \t]*=[ \t]*(?:\w+\.)?(?:APIRouter|Blueprint|Router|RouteTableDef)\(([^)]*)\)")
    # FastAPI `api.include_router(users.router, prefix="/users")`, Flask `app.register_blueprint(bp, url_prefix="/x")`
    MOUNT_RE = re.compile(rb"(?m)^[ \t]*(\w+)\.(?:include_router|register_blueprint)\(\s*([\w.]+)([^)]*)\)")

    def _settings_entries(self, rel: str, src: bytes, mod: Fn) -> None:
        """`"context_processors": ["app.module.fn", ...]` in a settings file: the framework calls each function it names
        ([[python.setting]] rules). Resolved after parsing, like a handler named by reference."""
        for key, rx, rule in self.settings_lists:
            if key not in src:
                continue
            for m in rx.finditer(src):
                line = src.count(b"\n", 0, m.start()) + 1
                for sm in re.finditer(rb"[\"']([A-Za-z_][\w]*(?:\.[A-Za-z_]\w*)+)[\"']", m.group(1)):
                    dotted = sm.group(1).decode()
                    at = line + m.group(1).count(b"\n", 0, sm.start())
                    name = f"{rule.get('method', '')} {'.'.join(dotted.split('.')[-2:])}".strip()
                    self.ix.entries.append(Entry(rule["kind"], name, rel, at, decl=mod, method=rule.get("method", ""),
                                                 pending=[(mod, ("d", dotted, "", at, -1))]))

    def prescan(self, rel, src):
        for m in self.DEF_RE.finditer(src):
            self.fn_names.add(m.group(1).decode())
        if b"Annotated[" in src:
            for m in self.DEP_ALIAS_RE.finditer(src):
                self.dep_aliases.add(m.group(1).decode())
        parts = rel[:-3].split("/")
        if parts[-1] == "__init__":
            parts = parts[:-1]
        for i in range(len(parts)):
            self.tails[".".join(parts[i:])].append(rel)

    def parse(self, rel, src):
        tree = self.parser.parse(src)
        if TREE_HOOK is not None:
            TREE_HOOK(self.name, self.language, rel, src, tree)
        caps = QueryCursor(self.q).captures(tree.root_node)
        is_test_file = is_test_path(rel)
        mod = self.add_fn(Fn(rel, "python", "<module>", "", "", (0, len(src) + 1, 1, src.count(b"\n") + 2), module=True,
                             test=is_test_file))
        self.modfn[rel] = mod
        imports = self.imports.setdefault(rel, {})
        for node in caps.get("imp", []):
            self._import(rel, node, imports)
        for m in self.PREFIX_RE.finditer(src):
            pm = re.search(rb"(?:url_)?prefix\s*=\s*([\"'][^\"']*[\"'])", m.group(2))
            if pm:
                self.prefixes[(rel, m.group(1).decode())] = _unquote(pm.group(1).decode())
        if not is_test_file:
            for m in self.MOUNT_RE.finditer(src):
                pm = re.search(rb"(?:url_)?prefix\s*=\s*([^,]+)", m.group(3))
                self.mounts.append((rel, m.group(1).decode(), m.group(2).decode(),
                                    pm.group(1).decode("utf-8", "replace").strip() if pm else "",
                                    bool(pm and pm.group().startswith(b"url_prefix"))))
        if self.settings_lists and not is_test_file:
            self._settings_entries(rel, src, mod)
        class_rules: dict[int, tuple[dict, str]] = {}
        for node in caps.get("class", []):
            name = _t(node.child_by_field_name("name"))
            bases = []
            sup = node.child_by_field_name("superclasses")
            if sup is not None:
                for b in sup.named_children:
                    if b.type == "subscript":           # `Base[Model]`: the generic's own name
                        b = b.child_by_field_name("value") or b
                    if b.type in ("identifier", "attribute"):
                        bases.append(_t(b))
            self.classes[rel].setdefault(name, {"methods": {}, "bases": bases, "line": node.start_point[0] + 1,
                                                "end": node.end_point[0] + 1})
            for b in bases:
                self.subclasses[b.split(".")[-1]].append((rel, name))
            body = node.child_by_field_name("body")
            for st in (body.named_children if body is not None else ()):
                a = st.named_children[0] if st.type == "expression_statement" and st.named_children else None
                if a is None or a.type != "assignment":
                    continue
                left, typ, right = a.child_by_field_name("left"), a.child_by_field_name("type"), a.child_by_field_name("right")
                if left is None or left.type != "identifier":
                    continue
                if typ is not None:         # `main: "DataStore"`: what an attribute of the class holds
                    tt = _PY_WRAPPED.sub(r"\1", _t(typ).strip("\"' ")).split("|")[0].strip()
                    if _PY_DOTTED.fullmatch(tt) and tt[:1].isupper() and tt.split(".")[-1] not in _PY_NOT_A_CLASS:
                        self.attrs[(rel, name)].setdefault(_t(left), tt)
                if right is not None and right.type == "list" and _t(left) == "functions" and name.endswith("Settings"):
                    # arq `class WorkerSettings: functions = [send_email, ...]`: each is a job the worker runs
                    for item in right.named_children:
                        if item.type == "identifier":
                            self.ix.entries.append(Entry("job", _t(item), rel, item.start_point[0] + 1, decl=mod,
                                                         pending=[(mod, ("r", _t(item), "", item.start_point[0] + 1, -1))]))
                if right is not None and _t(left) in self.helper_attrs and right.type in ("identifier", "attribute"):
                    self.class_helpers[(rel, name)].append((_t(left), _t(right)))
                if right is not None and right.end_byte - right.start_byte < 4000:      # `PATH = "/x"`, `PATTERNS = patterns("/x")`
                    sm = _STR_RE.search(_t(right))
                    if sm:
                        self.class_strs[(rel, name)].setdefault(_t(left), _unquote(sm.group(0)))
            for dec in self._decorators(node):
                dotted, pos, kw = self._dec_parts(dec)
                for rx, rule in self.dec_rules:
                    if rule.get("on") == "class" and rule.get("views") and rx.search(dotted):
                        # `@register_model_view(Site, "edit")`: the framework routes to the class. Its verb methods,
                        # its own or inherited from the repository's base views, are the entry points.
                        parts = [_t(a) if a.type in ("identifier", "attribute") else _unquote(_t(a)) for a in pos[:2]
                                 if a.type in ("identifier", "attribute", "string")]
                        for key in rule.get("path_kwargs", ()):
                            if key in kw and kw[key].type == "string":
                                parts = parts[:1] + [_unquote(_t(kw[key]))]
                        e = Entry(rule["kind"], "", rel, dec.start_point[0] + 1, pending=[(mod, ("v", name, "", dec.start_point[0] + 1, -1))],
                                  decl=mod, path="/".join(x for x in parts if x) or name)
                        e.each = "verb"
                        self.ix.entries.append(e)
                        continue
                    if rule.get("on") == "class" and rx.search(dotted):
                        hit = apply_rule(self, rel, rule, rx.search(dotted), pos, kw, default_name=name)
                        class_rules[node.id] = (rule, (hit.name if hit else name) or name)
        pending_entries = []
        for node in sorted(caps.get("func", []), key=lambda n: n.start_byte):
            name = _t(node.child_by_field_name("name"))
            p = node.parent
            if p is not None and p.type == "decorated_definition":
                p = p.parent
            owner = p.parent if p is not None and p.type == "block" else p
            container, cls_node = "", None
            if owner is not None and owner.type == "class_definition":
                cls_node = owner
                container = _t(owner.child_by_field_name("name"))
            symbol = self._symbol(node, name)
            is_test = is_test_file
            fn = self.add_fn(Fn(rel, "python", name, symbol, container, node, method=bool(container), test=is_test))
            vars_: dict[str, str] = {}
            params = node.child_by_field_name("parameters")
            if params is not None:
                for prm in params.named_children:
                    if prm.type in ("typed_parameter", "typed_default_parameter"):
                        typ = prm.child_by_field_name("type")
                        pn = prm.child_by_field_name("name") or (prm.named_children[0] if prm.named_children else None)
                        tt = _PY_WRAPPED.sub(r"\1", _t(typ).strip("\"' "))
                        tt = tt.split("|")[0].strip()
                        if tt in self.dep_aliases:      # the parameter is filled by the dependency the alias names
                            fn.calls.append(("r", tt, "", prm.start_point[0] + 1, -1))
                        if pn is not None and _PY_DOTTED.fullmatch(tt) and tt[:1].isupper():
                            vars_[_t(pn)] = tt
            ret = node.child_by_field_name("return_type")
            rt = _PY_WRAPPED.sub(r"\1", _t(ret).strip("\"' ")) if ret is not None else ""
            fn.extra = {"vars": vars_, "ret": rt if _PY_DOTTED.fullmatch(rt) and rt[:1].isupper() else ""}
            body = node.child_by_field_name("body")
            if not fn.extra["ret"] and body is not None and b"return" in src[body.start_byte:body.end_byte]:
                # no annotation: what the body returns, `return Cls(...)` or a name (`return _client`, a module global
                # a getter fills once, or a local); _holds reads it when a caller needs the class
                start = src.rfind(b"\n", 0, body.start_byte) + 1
                fn.extra["rets"] = sorted({m.group(1).decode() + ("()" if m.group(2) else "")
                                           for m in _PY_RETURN.finditer(src, start, body.end_byte)})
            if container:
                self.classes[rel][container]["methods"].setdefault(name, fn)
                if name in self.helper_methods:     # `def get_serializer_class(self): return A if ... else B`
                    for hm in re.finditer(r"(?:\breturn|\belse)\s+([A-Z][\w.]*)\b(?!\s*\()", _t(node)):
                        self.class_helpers[(rel, container)].append((name, hm.group(1)))
            elif owner is not None and owner.type == "module":
                self.top[rel].setdefault(name, fn)
            line = node.start_point[0] + 1
            decs = self._decorators(node)
            body = node.child_by_field_name("body")
            if container and body is not None and body.end_byte - body.start_byte < 400 and b"NotImplementedError" in src[body.start_byte:body.end_byte]:
                fn.abstract = True      # a base method that only raises: its subclasses hold the code
            for dec in decs:
                dotted, pos, kw = self._dec_parts(dec)
                if container and dotted.split(".")[-1] == "abstractmethod":
                    fn.abstract = True
                if container and self.view_action_decorator.search(dotted):
                    self.action_fns.add(fn.id)
                if cls_node is not None and cls_node.id in class_rules:
                    rule, cname = class_rules[cls_node.id]
                    if re.search(rule["via"], dotted):
                        self.ix.entries.append(Entry(rule["kind"], cname if dotted.endswith(".run") else f"{cname}.{name}",
                                                     rel, line, targets=[fn]))
                        continue
                if not self.dec_pre.search(dotted):
                    continue        # no decorator rule can match
                for rx, rule in self.dec_rules:
                    if rule.get("on") == "class":
                        continue
                    m = rx.search(dotted)
                    if not m:
                        continue
                    if rule["kind"] in ("job", "cli", "consumer") and "." not in dotted and dotted not in rule.get("bare", ()):
                        continue        # a bare @command / @subscribe is too loose to trust
                    if rule.get("built_from") and not _py_built_from(src, dotted.split(".")[0], rule["built_from"]):
                        continue
                    hit = apply_rule(self, rel, rule, m, pos, kw, default_name=symbol)
                    if hit is None:
                        continue
                    if rule.get("dispatch"):
                        per_name = _py_dispatch(rel, node, fn, hit.method, src)
                        if per_name:
                            self.ix.entries.extend(per_name)
                            break
                    ename = hit.name
                    if hit.kind == "http":
                        prefix = self.prefixes.get((rel, dotted.split(".")[0]), "")
                        if hit.path is None:
                            ename = f"{hit.method or 'ANY'} {symbol}"
                        else:
                            ename = _http_name(hit.method, _join_path(prefix, hit.path))
                    elif hit.kind == "main":
                        ename = ("shutdown: " if re.search(r"stop|shutdown", dotted) else "startup: ") + symbol
                    self.ix.entries.append(Entry(hit.kind, ename, rel, line, targets=[fn], path=hit.path, method=hit.method))
                    if hit.kind == "http" and hit.path is not None:
                        self.routed.append((self.ix.entries[-1], rel, dotted.split(".")[0]))
                    break
            if is_test and (self.test_fn.search(name) and (not container or self.test_cls.search(container))):
                pending_entries.append(Entry("test", f"{rel}::{symbol}", rel, line, targets=[fn]))
        self.ix.entries.extend(pending_entries)
        if self.dep_aliases and b"Annotated[" in src:
            for m in self.DEP_ALIAS_RE.finditer(src):       # the alias stands in as a function that calls its dependency
                node = tree.root_node.descendant_for_byte_range(m.start(1), m.start(1))
                while node is not None and node.parent is not None and node.parent.type != "module":
                    node = node.parent
                if node is not None and m.group(1).decode() not in self.top[rel]:
                    self.top[rel][m.group(1).decode()] = self.add_fn(Fn(rel, "python", m.group(1).decode(), m.group(1).decode(), "", node,
                                                                        test=is_test_file))
        self.link(rel, src)
        for m in self.ASSIGN_RE.finditer(src):
            callee = m.group(5).decode()
            ann = m.group(4).decode() if m.group(4) else ""
            last = callee.split(".")[-1]
            what = ann if ann[:1].isupper() else (callee if last[:1].isupper() else "call:" + callee)
            if what.startswith("call:"):        # `store = hs.get_datastores().main`: an attribute of what the call returns
                am = _PY_CALL_ATTR.match(src, m.end())
                if am:
                    what += "#" + am.group(1).decode()
            var = m.group(3).decode()
            owner = self.ix.at_byte(rel, m.start(3))
            if m.group(2):
                if owner is not None and owner.container:
                    if var not in self.attrs[(rel, owner.container)]:
                        self.attr_fn[(rel, owner.container, var)] = owner
                    self.attrs[(rel, owner.container)].setdefault(var, what)
            elif owner is None or owner.module:
                if not m.group(1):
                    self.instances[rel].setdefault(var, what)
            elif owner.extra is not None:
                owner.extra["vars"].setdefault(var, what)
                if b"global" in src[owner.sb:owner.eb] and var in _globals(src[owner.sb:owner.eb]):
                    self.instances[rel].setdefault(var, what)       # `global _db; _db = Db()`: a module global set once
        for m in self.SUPER_KW_RE.finditer(src) if b"super().__init__(" in src else ():
            owner = self.ix.at_byte(rel, m.start())
            if owner is not None and owner.container:
                kws = dict(re.findall(r"(\w+)\s*=\s*([A-Z][\w.]*)\s*(?:,|$)", m.group(1).decode()))
                if kws:
                    self.super_kw.setdefault((rel, owner.container), kws)
        for m in self.SELF_PARAM_RE.finditer(src):      # `self.stores = stores` / `self.repo: Repo = repo`
            owner = self.ix.at_byte(rel, m.start(1))
            if owner is None or not owner.container or owner.extra is None:
                continue
            what = m.group(2).decode() if m.group(2) else owner.extra["vars"].get(m.group(3).decode(), "")
            if what[:1].isupper() and _PY_DOTTED.fullmatch(what) and what.split(".")[-1] not in _PY_NOT_A_CLASS:
                self.attrs[(rel, owner.container)].setdefault(m.group(1).decode(), what)
        m = self.MAIN_RE.search(src)
        if m:
            self.main_files[rel] = (src.count(b"\n", 0, m.start()) + 1, bool(self.service_main.search(src)))
            first = _MAIN_FIRST.search(src, m.end())
            if first is None or not _MAIN_CALL.fullmatch(first.group(1)):
                self.main_inline.add(rel)       # the block runs code of its own (sample data, prints), not one call
        local = set(self.top[rel]) | set(imports) | {n for c in self.classes[rel].values() for n in c["methods"]}
        # a bare name can only mean a function defined in this file (top level or inside another) or an import
        nested = {f.name for f in self.ix.by_file[rel] if not f.module and not f.container and f.lex is not None
                  and not f.lex.module}
        at = self.ix.at_byte
        bound: dict[tuple[int, str], bool] = {}

        def is_local(owner: Fn, name: str) -> bool:
            """A parameter or local variable that happens to share a function's name."""
            if owner.module:
                return False
            key = (owner.id, name)
            if key not in bound:
                bound[key] = _binds(PY_BIND, name, src[owner.sb:owner.eb])
            return bound[key]

        for node in caps.get("ref", []):
            name = _t(node)
            if name in local or name in nested:
                owner = at(rel, node.start_byte)
                if owner is not None and not is_local(owner, name):
                    owner.calls.append(("r", name, "", node.start_point[0] + 1, -1))
        pre = self.call_pre
        for node in caps.get("call", []):
            f = node.child_by_field_name("function")
            if f is None:
                continue
            ft = f.type
            if ft == "identifier":
                name, qual = _t(f), ""
            elif ft == "attribute":
                obj = f.child_by_field_name("object")
                name = _t(f.child_by_field_name("attribute"))
                if obj is None:
                    continue
                if obj.type in ("identifier", "attribute") and obj.end_byte - obj.start_byte < 80:
                    qual = _t(obj)
                elif obj.type == "call" and _t(obj).startswith("super("):
                    qual = "super"
                else:
                    qual = "?"
            else:
                continue
            owner = at(rel, node.start_byte) or mod
            args = node.child_by_field_name("arguments")
            line = node.start_point[0] + 1
            dotted = f"{qual}.{name}" if qual else name
            is_reg = False
            if pre.search(dotted):
                is_reg = self._registration(rel, node, dotted, args, owner, line)
            if name in self.fn_names or (not qual and name in imports) or (not qual and name in self.classes[rel]):
                owner.calls.append(("c", name, qual, line, -1))
            if args is not None and args.type == "argument_list" and not is_reg:
                for a in args.named_children:
                    if a.type == "keyword_argument":
                        a = a.child_by_field_name("value")
                        if a is None:
                            continue
                    if a.type == "identifier":
                        nm = _t(a)
                        # `Depends(get_db)` in a parameter list names the dependency, not a parameter
                        if (nm in local or nm in nested) and (name in ("Depends", "Security") or not is_local(owner, nm)):
                            owner.calls.append(("r", nm, "", line, -1))
                    elif a.type == "attribute":
                        o = a.child_by_field_name("object")
                        nm = _t(a.child_by_field_name("attribute"))
                        if o is not None and o.type == "identifier" and nm in self.fn_names:
                            q = _t(o)
                            if q in ("self", "cls") or q in imports:
                                owner.calls.append(("r", nm, q, line, -1))

    def _const_source(self, rel: str, name: str) -> tuple[str, str] | None:
        imp = self.imports.get(rel, {}).get(name)
        if imp is None or imp[1] is None:
            return None
        f = self.module_file(rel, imp[0], imp[2])
        return (f, imp[1]) if f else None

    def _symbol(self, node: Node, name: str) -> str:
        names, n = [name], node.parent
        while n is not None:
            if n.type in ("function_definition", "class_definition"):
                names.append(_t(n.child_by_field_name("name")))
            n = n.parent
        return ".".join(reversed(names))

    @staticmethod
    def _decorators(node: Node) -> list[Node]:
        p = node.parent
        if p is None or p.type != "decorated_definition":
            return []
        return [c for c in p.children if c.type == "decorator"]

    @staticmethod
    def _dec_parts(dec: Node) -> tuple[str, list[Node], dict[str, Node]]:
        expr = dec.named_children[0] if dec.named_children else None
        if expr is None:
            return "", [], {}
        if expr.type == "call":
            pos, kw = _args(expr.child_by_field_name("arguments"))
            return _t(expr.child_by_field_name("function")), pos, kw
        return _t(expr), [], {}

    def _handler_refs(self, node: Node, out: list[tuple], line: int) -> Node | None:
        """Function references inside a handler expression. Returns an inline lambda, if that is the handler."""
        if node.type == "identifier":
            out.append(("r", _t(node), "", line, -1))
        elif node.type == "attribute":
            o = node.child_by_field_name("object")
            if o is not None and o.type in ("identifier", "attribute"):
                out.append(("r", _t(node.child_by_field_name("attribute")), _t(o), line, -1))
        elif node.type == "call":
            f = node.child_by_field_name("function")
            if f is not None:
                self._handler_refs(f, out, line)
            pos, kw = _args(node.child_by_field_name("arguments"))
            for a in pos + list(kw.values()):
                self._handler_refs(a, out, line)
        elif node.type == "lambda":
            return node
        return None

    def _registration(self, rel, node, dotted, args, owner, line) -> bool:
        for rx, rule in self.call_rules:
            m = rx.search(dotted)
            if not m:
                continue
            pos, kw = _args(args)
            hit = apply_rule(self, rel, rule, m, pos, kw, chain_text=_t(node)[:200])
            if hit is None or not hit.handlers:
                continue
            if rule.get("rooted") and hit.kind == "http" and hit.path is not None and not hit.path.startswith(("/", "…", "^")):
                hit.path = "/" + hit.path        # Django `path("x/")`: relative to the site root, or to its include()
            refs: list[tuple] = []
            targets = []
            each = ""
            for h in hit.handlers:
                view = self._view_ref(h, rule, line)
                if view is not None:        # a class is registered: its methods are the entry points
                    refs.append(view)
                    each = "method" if view[0] == "V" else "verb"
                    if view[0] == "w":
                        hit.method = ""
                    continue
                if rule.get("views"):
                    continue
                lam = self._handler_refs(h, refs, line)
                if lam is not None:
                    targets.append(self.add_fn(Fn(rel, "python", "<lambda>", owner.symbol, owner.container, lam, inline=True,
                                                  test=owner.test)))
            refs = [r for r in refs if not (r[2] == "" and r[1] in ("None", "True", "False"))]
            if not refs and not targets:
                continue
            name = hit.name
            if hit.kind == "http":
                var = dotted.split(".")[0]
                name = _http_name(hit.method, _join_path(self.prefixes.get((rel, var), ""), hit.path or ""))
            elif not name:
                name = refs[-1][1] if refs else owner.symbol
            e = Entry(hit.kind, name, rel, line, targets=targets, pending=[(owner, r) for r in refs],
                      decl=owner, path=hit.path, method=hit.method, loop_only=bool(rule.get("loop_only")))
            if each == "verb":
                e.each = each
                e.path = _join_path(self.prefixes.get((rel, dotted.split(".")[0]), ""), hit.path or "")
            elif each:
                service = m.group(1) if m.lastindex else ""
                e.each, e.name = each, f"{hit.method or 'ANY'} {service}".strip()
                e.only = (lambda base=service + rule.get("each_class", ""): self._class_method_names(base))
            self.ix.entries.append(e)
            # the handler stays a reference of the calling function (an edge from it) for background loops,
            # for deferred calls (`keep_edge`: the caller's origin and the job both reach it) and for classes
            return not (rule.get("loop_only") or rule.get("keep_edge") or each)
        return False

    def _view_ref(self, node: Node, rule: dict, line: int) -> tuple | None:
        """A handler that is a class: `View.as_view()` in a route, the viewset of `router.register(...)`
        (`views = "class"`), or the servicer instance of a gRPC registration (`views = "service"`)."""
        mode = rule.get("views", "")
        if node.type == "call":
            f = node.child_by_field_name("function")
            if f is not None and f.type == "attribute" and _t(f.child_by_field_name("attribute")) in self.view_factories:
                node, mode = f.child_by_field_name("object"), "class"
            elif mode == "service" and f is not None:
                node = f                    # `add_FooServicer_to_server(FooService(db), server)`
            else:
                return None
        elif not mode:
            return None
        if node is None:
            return None
        kind = "V" if mode == "service" else ("w" if mode == "viewset" else "v")
        if node.type == "identifier":
            return (kind, _t(node), "", line, -1)
        if node.type == "attribute":
            o = node.child_by_field_name("object")
            if o is not None and o.type in ("identifier", "attribute"):
                return (kind, _t(node.child_by_field_name("attribute")), _t(o), line, -1)
        return None

    def _class_ref(self, fn: Fn, name: str, qual: str) -> tuple[str, str] | None:
        """(file, class) a name refers to: a class, or a variable holding an instance of one."""
        rel = fn.file
        if qual:
            if qual in ("self", "cls") and fn.container:
                return self._attr_class((rel, fn.container), name)
            got = self._lookup(rel, qual.split(".")[0])
            for part in qual.split(".")[1:]:
                if got is None or got[0] != "module":
                    return None
                got = self._lookup(got[1], part)
            if got is None or got[0] != "module":
                return None
            got = self._lookup(got[1], name)
        else:
            got = self._lookup(rel, name)
            if got is None:
                held = self._var_class(fn, name)
                return held if held else None
        return got[1] if got is not None and got[0] in ("class", "instance") else None

    def _mro(self, cls: tuple[str, str], depth: int = 0, seen: set | None = None) -> list[tuple[str, str]]:
        """The class and its bases that are declared in the repo, nearest first."""
        seen = seen if seen is not None else set()
        if cls in seen or depth > 6:
            return []
        seen.add(cls)
        out = [cls]
        info = self.classes.get(cls[0], {}).get(cls[1])
        for base in (info["bases"] if info else ()):
            got = self._lookup(cls[0], base.split(".")[0])
            if got is not None and got[0] == "module" and "." in base:
                got = self._lookup(got[1], base.split(".")[-1])
            if got is not None and got[0] == "class":
                out += self._mro(got[1], depth + 1, seen)
        return out

    def _view_methods(self, cls: tuple[str, str], kind: str) -> list[Fn]:
        """Entry-point methods of a registered class: HTTP verbs, viewset actions and `@action` methods of a
        view; every public method of a service. A method of a base class counts unless the class redefines it."""
        out: dict[str, Fn] = {}
        for file, cname in self._mro(cls):
            for mname, f in self.classes.get(file, {}).get(cname, {}).get("methods", {}).items():
                if mname in out:
                    continue
                if kind == "V":
                    if not mname.startswith("_"):
                        out[mname] = f
                elif mname in self.view_verbs or mname in self.view_actions or f.id in self.action_fns:
                    out[mname] = f
        if kind != "V" and self.view_provided:
            # `class X(ModelViewSet)` with no `update` of its own still serves PUT: the framework's method runs. It has
            # no source here, so a stand-in carries the entry point and the calls the framework makes from it.
            for file, cname in self._mro(cls):
                for base in self.classes.get(file, {}).get(cname, {}).get("bases", ()):
                    for action in self.view_provided.get(base.split(".")[-1], ()):
                        if action not in out:
                            out[action] = self._implicit_action(cls, action)
        return list(out.values())

    def _implicit_action(self, cls: tuple[str, str], action: str) -> Fn:
        key = (cls[0], cls[1], action)
        fn = self._implicit.get(key)
        if fn is None:
            line = self.classes[cls[0]][cls[1]]["line"]
            fn = self._implicit[key] = Fn(cls[0], "python", action, f"{cls[1]}.{action}", cls[1], (0, 0, line, line), method=True,
                                          test=is_test_path(cls[0]))
            fn.id = len(self.ix.fns)        # in the graph, not in the file's list of functions: no source line is inside it
            self.ix.fns.append(fn)
        return fn

    def _framework_edges(self) -> None:
        """Calls a framework makes that the source does not show: a view's actions run its serializer's methods."""
        if not self.framework_rules:
            return
        for (rel, cname), named in list(self.class_helpers.items()):
            if is_test_path(rel):
                continue
            callers = self._view_methods((rel, cname), "v")
            for sub in self.views_using((rel, cname), {}, collect=True):
                if sub != (rel, cname) and not self.class_helpers.get(sub):
                    callers = callers + self._view_methods(sub, "v")
            if not callers:
                continue
            for how, dotted in named:
                rule = next((r for r in self.framework_rules if how in r.get("attrs", ()) or how in r.get("methods", ())), None)
                got = self._lookup(rel, dotted.split(".")[0]) if rule else None
                if got is not None and got[0] == "module" and "." in dotted:
                    got = self._lookup(got[1], dotted.split(".")[-1])
                if got is None or got[0] != "class":
                    continue
                for file, hname in self._mro(got[1]):
                    for mname, m in self.classes.get(file, {}).get(hname, {}).get("methods", {}).items():
                        reads, writes = rule["_reads"].search(mname), rule["_writes"].search(mname)
                        if not (reads or writes):
                            continue
                        for c in callers:
                            if c.id == m.id or c.test or rule["_never"].search(c.name):
                                continue
                            # the helper's `create` runs for a creating action, its `update` for an updating one
                            if c.id not in self.action_fns and ((mname == "create" and c.name in ("update", "partial_update", "put", "patch"))
                                                                or (mname == "update" and c.name in ("create", "post"))):
                                continue
                            if reads or rule["_write_actions"].search(c.name) or c.id in self.action_fns:
                                self.ix.framework_edges.setdefault((m.id, c.id), rule.get("label", "called by the framework"))

    def class_at(self, rel: str, line: int) -> tuple[str, str] | None:
        """The innermost class whose body holds a line (asked for lines outside every method)."""
        best = None
        for cname, info in self.classes.get(rel, {}).items():
            if info["line"] <= line <= info.get("end", 0) and (best is None or info["line"] >= best[1]):
                best = (cname, info["line"])
        return (rel, best[0]) if best else None

    def views_using(self, cls: tuple[str, str], by_view: dict, depth: int = 0, seen: set | None = None, collect: bool = False,
                    names: dict | None = None) -> list:
        """Entry points of a view class and of the classes that inherit from it: a `queryset = ...` written in a
        class body is read by the methods the framework calls on that class and on its subclasses."""
        seen = seen if seen is not None else set()
        names = names if names is not None else {}
        if cls in seen or depth > 4:
            return []
        seen.add(cls)
        out = [cls] if collect else list(by_view.get(cls, ()))      # `collect`: the classes themselves
        # Subclasses are listed by the base's name, so every class of one name has the same list. Walking it again
        # from a class of that name at the same depth or deeper finds nothing new (all of it is seen or too deep);
        # without this, a few thousand classes called `Migration` cost the square of their number.
        if names.get(cls[1], 99) > depth:
            names[cls[1]] = depth
            for sub in self.subclasses.get(cls[1], ()):
                out += self.views_using(sub, by_view, depth + 1, seen, collect, names)
        return out

    def _class_method_names(self, cname: str) -> set[str] | None:
        """Method names of the one class in the repo called `cname` (a generated gRPC servicer base), else None."""
        found = [info for classes in self.classes.values() for n, info in classes.items() if n == cname]
        return set(found[0]["methods"]) if len(found) == 1 else None

    def _import(self, rel: str, node: Node, imports: dict) -> None:
        if node.type == "import_statement":
            for c in node.named_children:
                if c.type == "dotted_name":
                    full = _t(c)
                    imports.setdefault(full.split(".")[0], (full.split(".")[0], None, 0))
                    if "." in full:
                        imports.setdefault(full, (full, None, 0))
                elif c.type == "aliased_import":
                    imports[_t(c.child_by_field_name("alias"))] = (_t(c.child_by_field_name("name")), None, 0)
            return
        mod_node = node.child_by_field_name("module_name")
        if mod_node is None:
            return
        text = _t(mod_node)
        level = len(text) - len(text.lstrip("."))
        module = text.lstrip(".")
        for c in node.named_children:
            if c is mod_node or c.start_byte < mod_node.end_byte:
                continue
            if c.type == "dotted_name":
                imports[_t(c)] = (module, _t(c), level)
            elif c.type == "aliased_import":
                imports[_t(c.child_by_field_name("alias"))] = (module, _t(c.child_by_field_name("name")), level)
            elif c.type == "wildcard_import":
                self.stars[rel].append((module, level))

    # -- resolution -----------------------------------------------------------
    def module_file(self, rel: str, module: str, level: int = 0) -> str | None:
        key = (_dirname(rel), module, level)
        if key in self._mod_cache:
            return self._mod_cache[key]
        result = None
        if level:
            base = os.path.dirname(rel).split("/") if os.path.dirname(rel) else []
            base = base[: len(base) - (level - 1)] if level > 1 else base
            stem = "/".join(base + (module.split(".") if module else []))
            for cand in (stem + ".py", stem + "/__init__.py"):
                if cand in self.ix.files_seen:
                    result = cand
                    break
        else:
            cands = self.tails.get(module, [])
            want = module.replace(".", "/")
            cands = [c for c in cands if c[:-3].endswith(want) or c.endswith(want + "/__init__.py")]
            if len(cands) == 1:
                result = cands[0]
            elif cands:
                here = os.path.dirname(rel).split("/")

                def shared(c: str) -> int:
                    n = 0
                    for a, b in zip(here, c.split("/")):
                        if a != b:
                            break
                        n += 1
                    return n
                # a module name resolves from the importing file's own tree first
                roots = sorted(cands, key=lambda c: (-shared(c), len(c)))
                if shared(roots[0]) > shared(roots[1]) or len(roots[0]) < len(roots[1]) and shared(roots[0]) == shared(roots[1]) and shared(roots[0]) > 0:
                    result = roots[0]
        self._mod_cache[key] = result
        return result

    def _lookup(self, rel: str, name: str, depth: int = 0) -> tuple[str, object] | None:
        """What `name` means at the top level of file `rel`: ("fn", Fn) | ("class", (file, name)) | ("module", file)."""
        if depth > 4:
            return None
        fn = self.top[rel].get(name)
        if fn is not None:
            return ("fn", fn)
        if name in self.classes[rel]:
            return ("class", (rel, name))
        inst = self.instances.get(rel, {}).get(name)
        if inst is not None:
            cls = self._holds(rel, None, inst, depth + 1)
            return ("instance", cls) if cls is not None else None
        imp = self.imports.get(rel, {}).get(name)
        if imp is not None:
            module, attr, level = imp
            if attr is None:
                f = self.module_file(rel, module, level)
                return ("module", f) if f else None
            f = self.module_file(rel, module, level)
            if f is not None:
                got = self._lookup(f, attr, depth + 1)
                if got is not None:
                    return got
            sub = self.module_file(rel, f"{module}.{attr}" if module else attr, level)
            if sub is not None:
                return ("module", sub)
            return None
        for module, level in self.stars.get(rel, ()):
            f = self.module_file(rel, module, level)
            if f is not None and f != rel:
                got = self._lookup(f, name, depth + 1)
                if got is not None:
                    return got
        return None

    def _holds(self, rel: str, fn: Fn | None, what: str, depth: int = 0) -> tuple[str, str] | None:
        """(file, class) a variable holds, from `Cls(...)`, an annotation, or the return annotation of `call:f`."""
        if depth > 4:
            return None
        if what.startswith("call:") and "#" in what:
            what, _, attr = what.partition("#")
            cls = self._holds(rel, fn, what, depth)
            return self._attr_class(cls, attr) if cls is not None else None
        if what.startswith("call:"):
            dotted = what[5:]
            ctx = fn or self.modfn.get(rel)
            if ctx is None or self._nesting > 4:
                return None
            self._nesting += 1          # `x = x.next()` and mutually defined names must not recurse forever
            try:
                targets = self.resolve(ctx, ("c", dotted.split(".")[-1], ".".join(dotted.split(".")[:-1]), 0, -1), depth + 1)
            finally:
                self._nesting -= 1
            rets = {(t.file, t.extra["ret"]) for t in targets if t.extra and t.extra["ret"]}
            if len(rets) == 1:
                f, r = next(iter(rets))
                return self._holds(f, None, r, depth + 1)
            if rets or len(targets) != 1 or not (targets[0].extra or {}).get("rets"):
                return None
            self._nesting += 1          # returns that call each other end here too
            try:
                return self._returned(targets[0])
            finally:
                self._nesting -= 1
        got = self._lookup(rel, what.split(".")[0], depth + 1)
        for part in what.split(".")[1:]:
            if got is None or got[0] != "module":
                return None
            got = self._lookup(got[1], part, depth + 1)
        return got[1] if got is not None and got[0] == "class" else None

    def _returned(self, t: Fn) -> tuple[str, str] | None:
        """(file, class) a function with no return annotation returns, when every return its body names agrees:
        `return Cls(...)`, `return x` with `x = Cls()` local, or a module global (`_client = Cls()` at the top, or set
        under `global _client` by a getter). Name lookups start a fresh depth (an import chain of its own); calls
        followed are bounded by `_nesting`."""
        got = set()
        for r in t.extra["rets"]:
            if r.endswith("()"):
                r = r[:-2]
                if r.split(".")[-1][:1].isupper():
                    cls = self._holds(t.file, None, r)
                elif r != t.name:       # `return get_client()`: what that one returns
                    cls = self._holds(t.file, t, "call:" + r)
                else:
                    continue
            else:
                what = t.extra["vars"].get(r) or self.instances.get(t.file, {}).get(r)
                if what is None or what == f"call:{t.name}":
                    continue
                cls = self._holds(t.file, t, what)
            if cls is not None:
                got.add(cls)
        return next(iter(got)) if len(got) == 1 else None

    def _attr_class(self, cls: tuple[str, str], attr: str, depth: int = 0, origin: tuple[str, str] | None = None) -> tuple[str, str] | None:
        """(file, class) held by attribute `attr` of a class, from its annotation or `self.attr = Cls(...)`,
        looked up through the class's bases."""
        if depth > 6:
            return None
        what = self.attrs.get(cls, {}).get(attr)
        if what is not None:
            got = self._holds(cls[0], self.attr_fn.get((cls[0], cls[1], attr)), what, depth + 1)
            if got is None and origin is not None and what.startswith("call:") and "." not in what and "#" not in what:
                # `self.crud = crud_model(model)` in a generic base: the class the subclass names in super().__init__()
                for sub in self._mro(origin):
                    name = self.super_kw.get(sub, {}).get(what[5:])
                    if name:
                        return self._holds(sub[0], None, name, depth + 1)
            return got
        info = self.classes.get(cls[0], {}).get(cls[1])
        for base in (info["bases"] if info else ()):
            got = self._lookup(cls[0], base.split(".")[0])
            if got is not None and got[0] == "module" and "." in base:
                got = self._lookup(got[1], base.split(".")[-1])
            if got is not None and got[0] == "class":
                found = self._attr_class(got[1], attr, depth + 1, origin or cls)
                if found is not None:
                    return found
        return None

    def _var_class(self, fn: Fn, qual: str, depth: int = 0) -> tuple[str, str] | None | bool:
        """Class of the object a call is made on; False when it is known to be a library object."""
        parts = qual.split(".")
        what = None
        if parts[0] in ("self", "cls") and len(parts) == 2 and fn.container:
            what = self.attrs.get((fn.file, fn.container), {}).get(parts[1])
            if what is None:        # set by a base class: `self.store` from the handler base
                cls = self._attr_class((fn.file, fn.container), parts[1])
                if cls is not None:
                    return cls
        elif parts[0] in ("self", "cls") and 2 < len(parts) <= 5 and fn.container:
            # `self.controllers.purge_events.run()`: each attribute's class in turn
            cls = (fn.file, fn.container)
            for part in parts[1:]:
                cls = self._attr_class(cls, part)
                if cls is None:
                    return None
            return cls
        elif len(parts) == 1:
            scope = fn
            while scope is not None and what is None:
                if scope.extra is not None:
                    what = scope.extra["vars"].get(parts[0])
                scope = scope.lex
        if what is None:
            return None
        ctx = fn
        if parts[0] in ("self", "cls") and fn.container:
            # `self.store = hs.get_store()` is read where it was assigned: `hs` is a name of that method
            ctx = self.attr_fn.get((fn.file, fn.container, parts[1]), fn)
        cls = self._holds(fn.file, ctx, what, depth)
        if cls is None:
            # `x = Thing(...)` where Thing is imported from a library: its methods are not ours
            head = what.removeprefix("call:").split(".")[0]
            return False if not what.startswith("call:") and head in self.imports.get(fn.file, {}) else None
        return cls

    def _class_method(self, file: str, cls: str, name: str, depth: int = 0) -> Fn | None:
        info = self.classes.get(file, {}).get(cls)
        if info is None or depth > 4:
            return None
        fn = info["methods"].get(name)
        if fn is not None:
            return fn
        for base in info["bases"]:
            got = self._lookup(file, base.split(".")[0])
            if got is None:
                continue
            if got[0] == "class":
                found = self._class_method(got[1][0], got[1][1], name, depth + 1)
            elif got[0] == "module" and "." in base:
                found = self._class_method(got[1], base.split(".")[-1], name, depth + 1)
            else:
                found = None
            if found is not None:
                return found
        return None

    def _with_overrides(self, cls: tuple[str, str], name: str, found: Fn, limit: int = 0) -> list[Fn]:
        """A method called on a value typed as `cls` may run in a subclass that redefines it: the method found,
        and the redefinitions in the classes derived from `cls` (by name, three levels; none when too many)."""
        out, seen, todo = [found], {cls}, [(cls, 0)]
        while todo:
            (_, cname), depth = todo.pop()
            if depth >= 3:
                continue
            for sub in self.subclasses.get(cname, ()):
                if sub in seen:
                    continue
                seen.add(sub)
                todo.append((sub, depth + 1))
                m = self.classes.get(sub[0], {}).get(sub[1], {}).get("methods", {}).get(name)
                if m is not None and m not in out and not (m.test and not found.test):
                    out.append(m)
        return out if len(out) <= (limit or self.ix.settings.max_overrides) else [found]

    def _as_fn(self, got, kind: str) -> list[Fn]:
        if got is None:
            return []
        if got[0] == "fn":
            return [got[1]]
        if got[0] == "class" and kind == "c":
            init = self._class_method(got[1][0], got[1][1], "__init__")
            return [init] if init is not None else []
        return []

    def resolve(self, fn, call, depth: int = 0):
        kind, name, qual, _line, _n = call
        rel = fn.file
        if depth > 3:
            return []
        if kind == "d":         # "package.module.function", named in a settings file
            module, _, attr = name.rpartition(".")
            f = self.module_file(rel, module) if module else None
            return self._as_fn(self._lookup(f, attr), "r") if f else []
        if kind in ("v", "w", "V"):
            cls = self._class_ref(fn, name, qual)
            if cls is None:
                return []
            if kind == "w" and not any(self.viewset_bases.search(b) for c in self._mro(cls)
                                       for b in self.classes[c[0]][c[1]]["bases"]):
                return []           # `registry.register("name", Thing)`: not a viewset
            self.last_view = cls
            return self._view_methods(cls, kind)
        if not qual:
            f = fn
            while f is not None and not f.module:       # a function defined inside this one
                g = self.lex_child(rel, f, name, containers=False)
                if g is not None:
                    return [g]
                f = f.lex
            return self._as_fn(self._lookup(rel, name), kind)
        head = qual.split(".")[0]
        if qual in ("self", "cls", "super") and fn.container:
            if qual == "super":
                info = self.classes[rel].get(fn.container, {"bases": []})
                for base in info["bases"]:
                    got = self._lookup(rel, base.split(".")[0])
                    if got and got[0] == "class":
                        m = self._class_method(got[1][0], got[1][1], name)
                        if m is not None:
                            return [m]
                return []
            m = self._class_method(rel, fn.container, name)
            if m is not None:
                if m.abstract and qual == "self":
                    # the base's method is a declaration: the call runs a subclass's (when they are few)
                    return self._with_overrides((rel, fn.container), name, m, 1 + self.ix.settings.max_abstract_overrides)
                return [m]
            # a mixin calling a method that another mixin of the same concrete class provides
            subs = self.subclasses.get(fn.container, [])
            found = [m for m in (self._class_method(f, c, name) for f, c in subs[:6]) if m is not None]
            if found:
                return list(dict.fromkeys(found))[:3]
            return self.by_unique_name(fn, name, -1, methods=True, same_file_max=1, repo_wide=False) if kind == "c" else []
        held = self._var_class(fn, qual, depth) if qual != "?" else None
        if held is False:
            return []
        if held and any(b.split(".")[-1] == "Protocol" for b in self.classes.get(held[0], {}).get(held[1], {}).get("bases", ())):
            held = None         # a structural type: its implementations do not derive from it, so the name decides
        if held:
            m = self._class_method(held[0], held[1], name)
            return self._with_overrides(held, name, m) if m is not None else []
        got = self._lookup(rel, head) if head not in ("self", "cls") else None
        rest = qual.split(".")[1:]
        if got is not None:
            while rest and got is not None and got[0] == "module":
                got = self._lookup(got[1], rest[0])
                rest = rest[1:]
            if got is None or rest:
                return []
            if got[0] == "module":
                return self._as_fn(self._lookup(got[1], name), kind)
            if got[0] in ("class", "instance"):
                m = self._class_method(got[1][0], got[1][1], name)
                return [m] if m is not None else []
            return []
        if head in self.imports.get(rel, {}) or kind == "r":
            return []       # an external library, or a reference through an unknown object
        if qual == "?" and name in self.ix.ambiguous:
            return []
        imported = self._imported_files(rel)
        return self.by_unique_name(fn, name, -1, methods=True, scope=lambda c: c.file in imported, repo_wide=False)

    def _imported_files(self, rel: str) -> set[str]:
        cache = self.__dict__.setdefault("_imp_files", {})
        got = cache.get(rel)
        if got is None:
            got = set()
            for module, attr, level in self.imports.get(rel, {}).values():
                f = self.module_file(rel, module, level)
                if f:
                    got.add(f)
                if attr:
                    sub = self.module_file(rel, f"{module}.{attr}" if module else attr, level)
                    if sub:
                        got.add(sub)
            cache[rel] = got
        return got

    def _class_entries(self) -> None:
        """Entry points from `[[python.class]]` rules: a method whose name matches, in a class whose own name
        or one of whose bases (through the classes of the repo, by name) matches `bases` when the rule has it."""
        if not self.class_rules:
            return
        bases_of: dict[str, set[str]] = defaultdict(set)
        for classes in self.classes.values():
            for cname, info in classes.items():
                bases_of[cname].update(b.split(".")[-1] for b in info["bases"])
        family: dict[str, set[str]] = {}

        def ancestors(cname: str) -> set[str]:
            got = family.get(cname)
            if got is None:
                got = family[cname] = set()
                todo = [cname]
                while todo and len(got) < 64:
                    for b in bases_of.get(todo.pop(), ()):
                        if b not in got:
                            got.add(b)
                            todo.append(b)
            return got

        for rel, classes in self.classes.items():
            if is_test_path(rel):
                continue
            for cname, info in classes.items():
                for mname, fn in info["methods"].items():
                    for mrx, brx, rule in self.class_rules:
                        m = mrx.search(mname)
                        if not m or fn.test:
                            continue
                        if brx is not None and not any(brx.search(b) for b in ancestors(cname)):
                            continue
                        kind = rule["kind"]
                        if kind == "http":
                            spec = rule.get("method", "")
                            method = (m.group(1).upper() if m.lastindex else "") if spec == "$1" else spec
                            path = next((self.class_strs[(rel, cname)][a] for a in rule.get("path_attrs", [])
                                         if a in self.class_strs.get((rel, cname), {})), None)
                            name = _http_name(method, path) if path is not None else f"{method or 'ANY'} {cname}"
                            if path is None and spec != "$1" and m.lastindex:      # `resolve_(\w+)`: the field the method serves
                                name += "." + m.group(1)
                            self.ix.entries.append(Entry("http", name, rel, fn.start, targets=[fn], path=path, method=method))
                        else:
                            label = next((self.class_strs[(rel, cname)][a] for a in rule.get("name_attrs", [])
                                          if a in self.class_strs.get((rel, cname), {})), None)
                            if not label and rule.get("name_file"):
                                label = rule["name_file"].format(stem=rel.rsplit("/", 1)[-1].rsplit(".", 1)[0])
                            self.ix.entries.append(Entry(kind, label or fn.symbol, rel, fn.start, targets=[fn]))
                        break
                self._inherited_entry(rel, cname, info, ancestors)

    def _inherited_entry(self, rel: str, cname: str, info: dict, ancestors) -> None:
        """A class a rule with `inherit = true` serves that defines none of the rule's methods: the method comes from one
        of its bases in the repository (a GraphQL mutation that overrides only `save` / `clean_input` and inherits
        `perform_mutation`). The class is the entry point when nothing in the repository subclasses it (a base meant
        for others is not one); its targets are the inherited method and the class's own methods, which the inherited
        one calls back."""
        if self.subclasses.get(cname):
            return
        for mrx, brx, rule in self.class_rules:
            if not rule.get("inherit") or any(mrx.search(m) for m in info["methods"]):
                continue
            if brx is not None and not any(brx.search(b) for b in ancestors(cname)):
                continue
            todo, seen, got = [b.split(".")[-1] for b in info["bases"]], set(), None
            while todo and got is None and len(seen) < 64:
                b = todo.pop(0)
                if b in seen:
                    continue
                seen.add(b)
                if self._class_homes is None:
                    self._class_homes = defaultdict(list)
                    for r, c in self.classes.items():
                        for n, i in c.items():
                            self._class_homes[n].append((r, i))
                homes = self._class_homes.get(b, [])
                if len(homes) != 1:
                    continue
                for mname, fn in homes[0][1]["methods"].items():
                    if mrx.search(mname) and not fn.test:
                        got = fn
                        break
                todo.extend(x.split(".")[-1] for x in homes[0][1]["bases"])
            if got is None:
                continue
            own = [fn for fn in info["methods"].values() if not fn.test and not fn.name.startswith("__")]
            self.ix.entries.append(Entry("http", f"{rule.get('method') or 'ANY'} {cname}", rel, info["line"], targets=[got] + own,
                                         method=rule.get("method", "")))
            return

    def _mount_prefixes(self) -> None:
        """A router mounted into another (`include_router`, `register_blueprint`): its routes get the parent's prefixes.
        A router mounted twice keeps its own name."""
        parents: dict[tuple[str, str], list] = defaultdict(list)
        for rel, parent, ref, expression, override in self.mounts:
            prefix = ""
            if expression:
                # Only use an unambiguous literal or constant from the imported settings module.
                scope, _, field = expression.rpartition(".")
                source = rel
                if scope:
                    imp = self.imports.get(rel, {}).get(scope)
                    source = self.module_file(rel, imp[0], imp[2]) if imp else None
                literal = expression.startswith(('"', "'"))
                if literal or (source and (self.ix.consts.lookup("python", source, field) or (None,))[0] == source):
                    value, known = self.ix.consts.eval("python", source or rel, expression)
                    if known:
                        prefix = value
            head, _, var = ref.rpartition(".")
            imports = self.imports.get(rel, {})
            if not head and ref not in imports:
                child = (rel, ref)
            else:
                imp = imports.get(head or ref)
                if imp is None:
                    continue
                module, attr, level = imp
                if head:
                    child = (self.module_file(rel, ".".join(p for p in (module, attr) if p), level), var)
                else:
                    child = (self.module_file(rel, module, level), attr or "")
            if child[0] and child[1]:
                parents[child].append(((rel, parent), prefix, override))

        def declared(key):
            # Flask registration may override the blueprint's declared prefix.
            mounts = parents.get(key, ())
            return "" if len(mounts) == 1 and mounts[0][2] else self.prefixes.get(key, "")

        def mount(key: tuple, depth: int = 0) -> str | None:
            ps = parents.get(key)
            if not ps:
                return ""
            if len(ps) > 1 or depth > 6:
                return None
            up = mount(ps[0][0], depth + 1)
            return None if up is None else _join_path(_join_path(up, declared(ps[0][0])), ps[0][1])

        for e, rel, var in self.routed:
            key = (rel, var)
            # A blueprint is often defined in a package and imported into its route modules.
            imp = self.imports.get(rel, {}).get(var)
            if imp and imp[1]:
                key = (self.module_file(rel, imp[0], imp[2]), imp[1])
            pre = mount(key)
            local = declared(key)
            if pre is not None and (pre or local):
                e.name = _http_name(e.method, _join_path(pre, _join_path(local, e.path)))

    def finish(self):
        self._mount_prefixes()
        self._class_entries()
        self._framework_edges()
        by_product = set()      # files the product's own code imports (not tests)
        for rel in self.imports:
            got = self._imported_files(rel)
            self.imported_files |= got
            if not is_test_path(rel):
                by_product |= got - {rel}
        for rel, (line, service) in self.main_files.items():
            mod = self.modfn[rel]
            if is_test_path(rel):
                continue
            e = Entry("main" if service else "cli", f"python {rel}", rel, line, targets=[mod])
            if not service and rel in by_product and rel in self.main_inline:
                e.tag = "imported"      # the inline `__main__` block of a module the product imports: a demo or self-test
            self.ix.entries.append(e)


# --------------------------------------------------------------------------- Rust

RUST_BIND = (r"\b(?:let|for|mut|ref)\s+(?:mut\s+)?NAME\b|\bNAME\s*:[^:]|\|[^|\n]*\bNAME\b[^|\n]*\||"
             r"\b[A-Z]\w*\s*\(\s*(?:mut\s+)?NAME\s*\)|\blet\s*\([^)]*\bNAME\b|\bNAME\s*@|\{[^{}()]*\bNAME\s*[,}]")
PY_BIND = (r"\bNAME\s*(?::[^=\n]+)?=[^=]|\bfor\s+[^\n:]*\bNAME\b[^\n:]*\bin\b|\bas\s+NAME\b|"
           r"\bdef\s+\w+\s*\([^)]*\bNAME\b|\blambda\b[^:\n]*\bNAME\b[^:\n]*:|\bNAME\s*,[^=\n()]*=[^=]")
_BIND_CACHE: dict[tuple[str, str], object] = {}


_WORD_BYTES = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")


def _whole_words(text: bytes, word: bytes):
    """Start offsets where `word` (plain ASCII word characters) stands as a whole word: what `\\bword\\b` finds."""
    n, size, i = len(word), len(text), 0
    find = text.find
    while True:
        j = find(word, i)
        if j < 0:
            return
        e = j + n
        if (j and text[j - 1] in _WORD_BYTES) or (e < size and text[e] in _WORD_BYTES):
            i = j + 1
            continue
        yield j
        i = e


_BIND_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_BIND_KEYWORDS = {"for", "as", "def", "lambda", "in", "let", "mut", "ref"}
_BIND_HOLDERS = (b"Zcodecopboundnamez", b"zcodecopboundnamez")     # stands in for the name: same word class, same first-letter case


def _binds(template: str, name: str, body: bytes) -> bool:
    """True when `name` is bound as a local (parameter, let, pattern) in this function body.

    Compiling the template once per name is the slow part, so the usual case renames instead: every
    whole-word occurrence of the name in the body becomes a placeholder word and one pattern, compiled
    once per template for that placeholder, is searched. The templates only ever match the name as a
    whole word and treat it as a word, so the answer is the same. Names that are not plain ASCII words,
    keywords of the templates, or bodies that already hold the placeholder take the per-name pattern."""
    holder = _BIND_HOLDERS[0] if name[:1].isupper() and name[:1].isascii() else _BIND_HOLDERS[1]
    if _BIND_WORD.fullmatch(name) and name not in _BIND_KEYWORDS and b"codecopboundnamez" not in body:
        raw = name.encode()
        if raw not in body:
            return False            # every alternative of the templates needs the name itself
        rx = _BIND_CACHE.get((template, ""))
        if rx is None:
            rx = _BIND_CACHE[(template, "")] = (re.compile(template.replace("NAME", _BIND_HOLDERS[0].decode()).encode()),
                                                re.compile(template.replace("NAME", _BIND_HOLDERS[1].decode()).encode()))
        parts, start = [], 0
        for at in _whole_words(body, raw):
            parts.append(body[start:at])
            start = at + len(raw)
        if not parts:
            return False
        parts.append(body[start:])
        return rx[holder is _BIND_HOLDERS[1]].search(holder.join(parts)) is not None
    rx = _BIND_CACHE.get((template, name))
    if rx is None:
        rx = _BIND_CACHE[(template, name)] = re.compile(template.replace("NAME", re.escape(name)).encode())
    return rx.search(body) is not None


def _strip_generics(text: str) -> str:
    text = text.strip().lstrip("&").strip()
    for prefix in ("mut ", "dyn ", "impl "):
        if text.startswith(prefix):
            text = text[len(prefix):]
    depth, out = 0, []
    for ch in text:
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth -= 1
        elif depth == 0:
            out.append(ch)
    return "".join(out).strip().split("::")[-1].strip()


_RUST_WRAPPERS = ("Arc", "Box", "Rc", "Option", "Result", "Pin", "Cow", "Ref", "RefMut", "MutexGuard", "Lazy",
                  "OnceCell", "OnceLock", "State", "Extension", "Data", "Json")


def _rust_type(text: str) -> str:
    """`&Arc<Repo>`, `Result<Option<Repo>, Error>`, `impl Store + Send` -> `Repo` / `Store`."""
    text = text.strip()
    for _ in range(6):
        text = re.sub(r"^(&\s*)?('\w+\s+)?(mut\s+|dyn\s+|impl\s+)*", "", text).strip()
        m = re.match(r"^(?:[\w]+::)*(\w+)\s*<(.*)>$", text, re.S)
        if not m or m.group(1) not in _RUST_WRAPPERS:
            break
        inner, depth, cut = m.group(2), 0, None
        for i, ch in enumerate(inner):
            if ch in "<(":
                depth += 1
            elif ch in ">)":
                depth -= 1
            elif ch == "," and depth == 0:
                cut = i
                break
        text = inner[:cut] if cut is not None else inner
    text = text.split("+")[0].strip()
    return _strip_generics(text) if re.match(r"^[\w:<>,\s&']+$", text) else ""


def _rust_chain(node: Node | None, depth: int = 0) -> str | None:
    """A receiver as steps we can type later: `self.repo.pool()` -> `self.f:repo.m:pool`."""
    if node is None or depth > 5:
        return None
    t = node.type
    if t == "self":
        return "self"
    if t == "identifier":
        return "v:" + _t(node)
    if t == "field_expression":
        base = _rust_chain(node.child_by_field_name("value"), depth + 1)
        field = node.child_by_field_name("field")
        if base is None or field is None or field.type != "field_identifier":
            return None
        return f"{base}.f:{_t(field)}"
    if t == "call_expression":
        f = node.child_by_field_name("function")
        if f is None:
            return None
        if f.type == "generic_function":
            f = f.child_by_field_name("function")
        if f is None:
            return None
        if f.type == "field_expression":
            base = _rust_chain(f.child_by_field_name("value"), depth + 1)
            return None if base is None else f"{base}.m:{_t(f.child_by_field_name('field'))}"
        if f.type in ("identifier", "scoped_identifier") and f.end_byte - f.start_byte < 80:
            return "c:" + _t(f).replace(" ", "").replace("\n", "").replace(".", "")
        return None
    if t in ("await_expression", "try_expression", "reference_expression", "parenthesized_expression", "unary_expression"):
        kids = node.named_children
        return _rust_chain(kids[-1] if t != "await_expression" else kids[0], depth + 1) if kids else None
    return None


class Rust(Lang):
    name = "rust"

    FN_RE = re.compile(rb"\bfn\s+(\w+)")
    INLINE_MOD_RE = re.compile(rb"\bmod\s+(\w+)\s*\{")
    # clap: `#[derive(Subcommand)] enum Command { Add(AddArgs), Tx { #[command(subcommand)] command: TxCommand } }`
    CLI_ENUM_RE = re.compile(rb"#\[derive\([^)]*\bSubcommand\b[^)]*\)\]\s*(?:#\[[^\]]*\]\s*)*(?:pub(?:\([^)]*\))?\s+)?enum\s+(\w+)\s*\{")
    ALIAS_RE = re.compile(rb"\w\s+as\s+([a-z_]\w*)\s*[,;}]")
    MACRO_STR = re.compile(r'r#*"[\s\S]*?"#*|"(?:[^"\\]|\\.)*"')
    MACRO_CALL = re.compile(r"(?<![\w!.:])((?:[A-Za-z_]\w*\s*::\s*)*[a-z_]\w*)\s*\(")
    MACRO_METHOD = re.compile(r"\.\s*([a-z_]\w*)\s*\(")
    KEYWORDS = {"if", "while", "match", "for", "fn", "return", "loop", "let", "in", "as", "move", "async", "await", "else",
                "unsafe", "where", "impl", "dyn", "ref", "mut", "pub", "use", "mod", "crate", "self", "super"}

    def __init__(self, index, rules):
        super().__init__(index, rules)
        import tree_sitter_rust
        self.language = Language(tree_sitter_rust.language())
        self.parser = Parser(self.language)
        self.q = Query(self.language, """
            (function_item) @func
            (call_expression) @call
            (macro_invocation) @macro
            (use_declaration argument: (_) @use)
            (arguments (identifier) @ref)
            (arguments (scoped_identifier) @ref)
            (struct_item) @struct
            (let_declaration) @let
        """)
        self.fields: dict[tuple[str, str], set[str]] = defaultdict(set)    # (struct, field) -> type names
        self.known_types: set[str] = set()
        self.attr_rules = self._compile("attribute")
        self.call_rules = self._compile("call")
        self.call_pre = re.compile("|".join(f"(?:{r['match']})" for r in rules.get("call", [])) or r"\b\B")
        router = rules.get("router", {})
        self.route_names = set(router.get("route", []))
        self.method_names = set(router.get("methods", []))
        self.nest_names = set(router.get("nest", []))
        self.merge_names = set(router.get("merge", []))
        self.fallback_names = set(router.get("fallback", []))
        self.route_macros = set(router.get("macros", []))
        self.router_names = self.route_names | self.nest_names | self.merge_names | self.fallback_names
        self.reg_bytes = re.compile(b"|".join(re.escape(n.encode()) + rb"\s*\(" for n in sorted(self.router_names)) + rb"|spawn")
        self.uses: dict[str, dict[str, list[str]]] = {}
        self.globs: dict[str, list[list[str]]] = defaultdict(list)
        self.crate_of: dict[str, tuple[str, tuple[str, ...]]] = {}     # file -> (crate root dir, module path)
        self.crate_names: dict[str, str] = {}                           # crate name -> crate root dir
        self.mods: dict[tuple[str, tuple[str, ...]], str] = {}          # (crate root, module path) -> file
        self.free: dict[str, dict[str, list[Fn]]] = defaultdict(lambda: defaultdict(list))   # file -> name -> free fns
        self.by_type: dict[tuple[str, str], list[Fn]] = defaultdict(list)   # (type, method) -> fns
        self.trait_impls: dict[str, list[tuple[str, Fn]]] = defaultdict(list)    # type -> (trait, method) of its `impl Trait for Type` blocks
        self.fn_bounds: dict[str, set[str]] = defaultdict(set)                    # generic free function -> names in its bounds
        self.http_attr: dict[int, Entry] = {}
        self.inline_mods: dict[str, set[str]] = {}
        self.cli_enums: dict[str, str] = {}         # clap Subcommand enum -> its body
        self.cli_prefix: dict[str, list[str]] | None = None

    def prescan(self, rel, src):
        for m in self.FN_RE.finditer(src):
            self.fn_names.add(m.group(1).decode())
        for m in self.ALIAS_RE.finditer(src):       # `use a::real as alias`: calls go by the alias
            self.fn_names.add(m.group(1).decode())
        inline = {m.group(1).decode() for m in self.INLINE_MOD_RE.finditer(src)}
        if inline:
            self.inline_mods[rel] = inline
        for m in self.CLI_ENUM_RE.finditer(src):
            depth, j = 1, m.end()
            while j < len(src) and depth:
                depth += (src[j:j + 1] == b"{") - (src[j:j + 1] == b"}")
                j += 1
            self.cli_enums[m.group(1).decode()] = src[m.end():j].decode("utf-8", "replace")
        parts = rel.split("/")
        if "src" in parts:
            i = len(parts) - 1 - parts[::-1].index("src")
            root, tail = "/".join(parts[:i]), parts[i + 1:]
        else:
            root, tail = os.path.dirname(rel), [parts[-1]]
        stem = tail[-1][:-3]
        modpath = tuple(tail[:-1]) + (() if stem in ("mod", "lib", "main") else (stem,))
        self.crate_of[rel] = (root, modpath)
        self.mods.setdefault((root, modpath), rel)
        if root not in self.crate_names.values():
            name = os.path.basename(root) or self.ix.root.name
            try:
                cargo = (self.ix.root / root / "Cargo.toml").read_text(errors="replace")
                m = re.search(r'(?m)^\[package\][\s\S]*?^name\s*=\s*"([^"]+)"', cargo)
                if m:
                    name = m.group(1)
                # `[lib] name = "app_lib"`: the binary calls the library by this name (`app_lib::run()`)
                lib = re.search(r'(?m)^\[lib\][^\[]*?^name\s*=\s*"([^"]+)"', cargo)
                if lib:
                    self.crate_names.setdefault(lib.group(1).replace("-", "_"), root)
            except OSError:
                pass
            self.crate_names.setdefault(name.replace("-", "_"), root)

    def parse(self, rel, src):
        tree = self.parser.parse(src)
        if TREE_HOOK is not None:
            TREE_HOOK(self.name, self.language, rel, src, tree)
        caps = QueryCursor(self.q).captures(tree.root_node)
        file_test = is_test_path(rel) or bool(re.search(r"(^|/)(tests?|[^/]*_tests?|tests?_[^/]*|testing|test_support|test_helpers|bench[^/]*)\.rs$|(^|/)benches/", rel))
        uses = self.uses.setdefault(rel, {})
        for node in caps.get("use", []):
            for path, alias in self._expand_use(_t(node)):
                if path and path[-1] == "*":
                    self.globs[rel].append(path[:-1])
                elif path:
                    uses[alias or path[-1]] = path
        for node in caps.get("struct", []):
            sname = _t(node.child_by_field_name("name"))
            self.known_types.add(sname)
            body = node.child_by_field_name("body")
            if body is not None and body.type == "field_declaration_list":
                for fd in body.named_children:
                    if fd.type == "field_declaration":
                        ft = _rust_type(_t(fd.child_by_field_name("type")))
                        if ft:
                            self.fields[(sname, _t(fd.child_by_field_name("name")))].add(ft)
        test_mods: dict[int, bool] = {}
        for node in sorted(caps.get("func", []), key=lambda n: n.start_byte):
            name = _t(node.child_by_field_name("name"))
            container, names, in_test, p = "", [name], file_test, node.parent
            nested = False
            trait = ""
            while p is not None:
                pt = p.type
                if pt in ("impl_item", "trait_item"):
                    t = _strip_generics(_t(p.child_by_field_name("type") or p.child_by_field_name("name")))
                    if not container and not nested:
                        container = t
                        tr = p.child_by_field_name("trait") if pt == "impl_item" else None
                        trait = _strip_generics(_t(tr)) if tr is not None else ""
                    names.append(t)
                elif pt == "function_item":
                    nested = True
                    names.append(_t(p.child_by_field_name("name")))
                elif pt == "mod_item":
                    cached = test_mods.get(p.id)
                    if cached is None:
                        cached = any("test" in a for a in self._attrs(p))
                        test_mods[p.id] = cached
                    in_test = in_test or cached
                p = p.parent
            attrs = self._attrs(node)
            params = node.child_by_field_name("parameters")
            is_method, nparams = False, 0
            vars_: dict[str, tuple[str, str]] = {}
            if params is not None:
                for c in params.named_children:
                    if c.type == "self_parameter":
                        is_method = True
                    elif c.type in ("parameter", "variadic_parameter"):
                        nparams += 1
                        pat, typ = c.child_by_field_name("pattern"), c.child_by_field_name("type")
                        if pat is not None and typ is not None:
                            pname = re.sub(r"^.*\(\s*(?:mut\s+)?(\w+)\s*\)$", r"\1", _t(pat)).removeprefix("mut ").strip()
                            if pname.isidentifier():
                                vars_[pname] = ("t", _rust_type(_t(typ)))
            line = node.start_point[0] + 1
            entry_specs = []
            for attr in attrs:
                m0 = re.match(r"#!?\[\s*([\w:]+)\s*(?:\(([\s\S]*)\))?\s*\]", attr)
                if not m0:
                    continue
                aname, abody = m0.group(1), m0.group(2) or ""
                for rx, rule in self.attr_rules:
                    m = rx.search(aname)
                    if m:
                        entry_specs.append((rule, m, abody))
                        break
            if any(r["kind"] == "test" for r, _, _ in entry_specs):
                in_test = True
            fn = self.add_fn(Fn(rel, "rust", name, "::".join(reversed(names)), container, node, method=is_method,
                                nparams=nparams, test=in_test))
            ret = node.child_by_field_name("return_type")
            fn.extra = {"vars": vars_, "ret": _rust_type(_t(ret)) if ret is not None else ""}
            if container:
                self.known_types.add(container)
                self.by_type[(container, name)].append(fn)
                if trait:           # `impl Store for PgStore`: a `dyn Store` receiver reaches it
                    self.known_types.add(trait)
                    self.by_type[(trait, name)].append(fn)
                    self.trait_impls[container].append((trait, fn))
            elif not nested:
                self.free[rel][name].append(fn)
                # `fn route<Data>(..) where Data: Perform + Send`: the traits a type handed in by turbofish must implement
                bounds = " ".join(_t(node.child_by_field_name(k)) for k in ("type_parameters",) if node.child_by_field_name(k) is not None)
                bounds += " " + " ".join(_t(c) for c in node.named_children if c.type == "where_clause")
                if bounds.strip():
                    self.fn_bounds[name].update(re.findall(r"\b[A-Z]\w*", bounds))
            for rule, m, abody in entry_specs:
                kind = rule["kind"]
                if kind == "test":
                    self.ix.entries.append(Entry("test", f"{rel}::{fn.symbol}", rel, line, targets=[fn]))
                elif kind == "main":
                    self.ix.entries.append(Entry("main", f"main {self._main_name(rel)}", rel, line, targets=[fn]))
                elif kind == "http":
                    # `name = "fn"`: called by name, not by path (a Tauri command, an MCP tool)
                    method, path = (rule.get("method", ""), name) if rule.get("name") == "fn" else self._attr_route(rel, rule, m, abody)
                    if path is None:
                        continue
                    e = Entry("http", _http_name(method, path), rel, line, targets=[fn], path=path, method=method)
                    self.http_attr[fn.id] = e
                    self.ix.entries.append(e)
            if name == "main" and not container and not nested and not in_test and not any(r["kind"] == "main" for r, _, _ in entry_specs):
                self.ix.entries.append(Entry("main", f"main {self._main_name(rel)}", rel, line, targets=[fn]))
        calls = caps.get("call", [])
        self.link(rel, src)
        at = self.ix.at_byte
        reg_ids: set[int] = set()
        if self.reg_bytes.search(src):
            # routes and spawns first: a handler written inline becomes a function of its own
            before = len(self.ix.by_file[rel])
            for node in calls:
                f = node.child_by_field_name("function")
                if f is None:
                    continue
                if f.type == "field_expression":
                    fname = _t(f.child_by_field_name("field"))
                    if fname in self.router_names:
                        self._route(rel, node, fname, at(rel, node.start_byte), reg_ids)
                elif f.type in ("identifier", "scoped_identifier"):
                    text = _t(f).replace(" ", "")
                    if self.call_pre.search(text):
                        self._spawn(rel, node, text, at(rel, node.start_byte))
            if len(self.ix.by_file[rel]) != before:
                self.link(rel, src)
        if self.cli_enums and b"=>" in src and any(n.encode() + b"::" in src for n in self.cli_enums):
            before = len(self.ix.by_file[rel])
            self._cli_arms(rel, tree.root_node)
            if len(self.ix.by_file[rel]) != before:
                self.link(rel, src)
        for node in caps.get("let", []):
            pat = node.child_by_field_name("pattern")
            if pat is None or pat.type != "identifier":
                continue
            owner = at(rel, node.start_byte)
            while owner is not None and owner.extra is None:
                owner = owner.lex
            if owner is None:
                continue
            typ, value = node.child_by_field_name("type"), node.child_by_field_name("value")
            if typ is not None:
                owner.extra["vars"].setdefault(_t(pat), ("t", _rust_type(_t(typ))))
            elif value is not None:
                ch = _rust_chain(value)
                if ch is not None and ch != "v:" + _t(pat):
                    owner.extra["vars"].setdefault(_t(pat), ("x", ch))
        names = self.fn_names
        local = set(self.free[rel]) | set(uses)
        bound: dict[tuple[int, str], bool] = {}
        for node in caps.get("ref", []):
            if node.id in reg_ids:
                continue
            if node.type == "identifier":
                name = _t(node)
                if name in local and name in names:
                    owner = at(rel, node.start_byte)
                    if owner is None:
                        continue
                    key = (owner.id, name)
                    if key not in bound:
                        bound[key] = _binds(RUST_BIND, name, src[owner.sb:owner.eb])
                    if not bound[key]:
                        owner.calls.append(("r", name, "", node.start_point[0] + 1, -1))
            else:
                name = _t(node.child_by_field_name("name"))
                if name in names:
                    owner = at(rel, node.start_byte)
                    if owner is not None:
                        owner.calls.append(("r", name, _t(node.child_by_field_name("path")).replace(" ", ""),
                                            node.start_point[0] + 1, -1))
        for node in calls:
            f = node.child_by_field_name("function")
            if f is None:
                continue
            if f.type == "generic_function":
                f = f.child_by_field_name("function")
                if f is None:
                    continue
            ft = f.type
            if ft == "identifier":
                name, qual = _t(f), ""
            elif ft == "scoped_identifier":
                name = _t(f.child_by_field_name("name"))
                qual = _t(f.child_by_field_name("path")).replace(" ", "").replace("\n", "") or "crate"
            elif ft == "field_expression":
                name = _t(f.child_by_field_name("field"))
                if name not in names:
                    continue
                qual = "." + (_rust_chain(f.child_by_field_name("value")) or "")
            else:
                continue
            if name not in names and not (ft == "identifier" and name in uses):      # `use a::real as alias`
                continue
            owner = at(rel, node.start_byte)
            if owner is None:
                continue
            args = node.child_by_field_name("arguments")
            owner.calls.append(("c", name, qual, node.start_point[0] + 1, args.named_child_count if args is not None else -1))
        for node in caps.get("macro", []):
            mname = _t(node.child_by_field_name("macro")).split("::")[-1]
            owner = at(rel, node.start_byte)
            if mname in self.route_macros:
                self._routes_macro(rel, node, owner)
                continue
            if owner is None or node.end_byte - node.start_byte > 20000:
                continue
            p = node.parent
            inner = False
            while p is not None and p.type != "function_item":
                if p.type == "macro_invocation":
                    inner = True
                    break
                p = p.parent
            if inner:
                continue
            text = self.MACRO_STR.sub('""', _t(node))
            line = node.start_point[0] + 1
            for m in self.MACRO_CALL.finditer(text):
                path = m.group(1).replace(" ", "").replace("\n", "")
                name = path.split("::")[-1]
                if (name in names or ("::" not in path and name in uses)) and name not in self.KEYWORDS:
                    owner.calls.append(("c", name, "::".join(path.split("::")[:-1]), line, -1))
            for m in self.MACRO_METHOD.finditer(text):
                if m.group(1) in names:
                    owner.calls.append(("c", m.group(1), ".", line, -1))

    def _cli_arms(self, rel: str, root: Node) -> None:
        """A match arm on a clap subcommand (`Command::Add(args) => add(db, args)`) is where that command starts: a
        command-line entry point named by the subcommand, under the commands that hold it (`cli tx add`)."""
        if self.cli_prefix is None:
            kebab = lambda v: re.sub(r"(?<=[a-z0-9])([A-Z])", r"-\1", v).lower()
            parent: dict[str, tuple[str, str]] = {}
            for name, body in self.cli_enums.items():
                for m in re.finditer(r"\b([A-Z]\w*)\s*(\{[^{}]*\}|\([^()]*\))", body):
                    for child in re.findall(r"\b[A-Z]\w*\b", m.group(2)):
                        if child in self.cli_enums and child != name:
                            parent.setdefault(child, (name, kebab(m.group(1))))
            self.cli_prefix = {}
            for name in self.cli_enums:
                words, cur = [], name
                while cur in parent and len(words) < 6:
                    cur, word = parent[cur]
                    words.insert(0, word)
                self.cli_prefix[name] = words
        stack = [root]
        while stack:
            node = stack.pop()
            stack.extend(node.children)
            if node.type != "match_arm":
                continue
            pat, value = node.child_by_field_name("pattern"), node.child_by_field_name("value")
            m = re.search(r"\b(\w+)\s*::\s*([A-Z]\w*)", _t(pat)) if pat is not None and value is not None else None
            if m is None or m.group(1) not in self.cli_enums or b"(" not in value.text:
                continue            # an arm that calls nothing (a name, a flag) starts no work
            owner = self.ix.at_byte(rel, node.start_byte)
            if owner is None or owner.test:
                continue
            words = self.cli_prefix[m.group(1)] + [re.sub(r"(?<=[a-z0-9])([A-Z])", r"-\1", m.group(2)).lower()]
            fn = self.add_fn(Fn(rel, "rust", "<command>", owner.symbol, owner.container, value, inline=True))
            self.ix.entries.append(Entry("cli", "cli " + " ".join(words), rel, node.start_point[0] + 1, targets=[fn]))

    def _main_name(self, rel: str) -> str:
        root = self.crate_of[rel][0]
        if "/bin/" in rel or "/examples/" in rel:
            return rel
        return root or rel

    @staticmethod
    def _attrs(node: Node) -> list[str]:
        out, p = [], node.prev_sibling
        while p is not None and p.type in ("attribute_item", "line_comment", "block_comment", "inner_attribute_item"):
            if p.type == "attribute_item":
                out.append(_t(p))
            p = p.prev_sibling
        return out

    def _attr_route(self, rel: str, rule: dict, m: re.Match, body: str) -> tuple[str, str | None]:
        spec = rule.get("method", "")
        if spec == "utoipa":
            mm = re.match(r"\s*(get|post|put|delete|patch|head|options|trace)\b", body)
            pm = re.search(r"\bpath\s*=\s*(\"(?:[^\"\\]|\\.)*\"|[A-Za-z_][\w:]*)", body)
            if pm is None:
                return "", None
            path, _ = self.ix.consts.eval("rust", rel, pm.group(1))
            cm = re.search(r"\bcontext_path\s*=\s*(\"(?:[^\"\\]|\\.)*\"|[A-Za-z_][\w:]*)", body)
            if cm:
                path = _join_path(self.ix.consts.eval("rust", rel, cm.group(1))[0], path)
            if mm is None:
                mm = re.search(r"\bmethod\s*\(\s*(\w+)", body)
            return (mm.group(1).upper() if mm else ""), path
        pm = re.match(r"\s*(\"(?:[^\"\\]|\\.)*\"|[A-Z_][A-Z0-9_]*)", body)
        if pm is None:
            return "", None
        path, _ = self.ix.consts.eval("rust", rel, pm.group(1))
        if spec == "$1":
            return m.group(1).upper(), path
        mm = re.search(r"\bmethod\s*=\s*\"?(\w+)", body)
        return (mm.group(1).upper() if mm else ""), path

    @staticmethod
    def _expand_use(text: str) -> list[tuple[list[str], str]]:
        text = re.sub(r"\s+", " ", text.strip())
        out: list[tuple[list[str], str]] = []

        def walk(prefix: list[str], s: str) -> None:
            s = s.strip()
            if not s:
                return
            i = s.find("{")
            if i < 0:
                alias = ""
                if " as " in s:
                    s, alias = s.split(" as ", 1)
                parts = [p.strip() for p in s.split("::") if p.strip()]
                if parts and parts[-1] == "self":
                    parts = parts[:-1]
                out.append((prefix + parts, alias.strip()))
                return
            head = [p.strip() for p in s[:i].split("::") if p.strip()]
            depth, start, j = 0, i + 1, i
            for j in range(i, len(s)):
                ch = s[j]
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        walk(prefix + head, s[start:j])
                        break
                elif ch == "," and depth == 1:
                    walk(prefix + head, s[start:j])
                    start = j + 1
        try:
            walk([], text)
        except RecursionError:
            pass
        return out

    def _handler(self, rel: str, node: Node, owner: Fn | None, label: str, refs: list, targets: list, seen: set) -> None:
        """A handler argument: a function by name, or a closure / async block written inline."""
        line = node.start_point[0] + 1
        seen.add(node.id)
        if node.type == "identifier":
            refs.append(("r", _t(node), "", line, -1))
        elif node.type == "scoped_identifier":
            refs.append(("r", _t(node.child_by_field_name("name")), _t(node.child_by_field_name("path")).replace(" ", ""), line, -1))
        elif node.type == "generic_function":
            # `route_get::<GetPosts>`: a generic handler made for one type. It runs that type's methods of the traits
            # its bounds name (`where Data: Perform`), so those are reached by the route as well.
            f = node.child_by_field_name("function")
            if f is not None and f.type in ("identifier", "scoped_identifier"):
                self._handler(rel, f, owner, label, refs, targets, seen)
                fname = _t(f).rsplit("::", 1)[-1]
                types = node.child_by_field_name("type_arguments")
                for a in (types.named_children if types is not None else ()):
                    if a.type in ("type_identifier", "scoped_type_identifier", "generic_type"):
                        refs.append(("G", _strip_generics(_t(a)).rsplit("::", 1)[-1], fname, line, -1))
        elif node.type in ("closure_expression", "async_block"):
            sym = (owner.symbol if owner else "") or label
            targets.append(self.add_fn(Fn(rel, "rust", "<closure>", sym, owner.container if owner else "", node, inline=True,
                                          test=owner.test if owner else False)))
        elif node.type == "call_expression":
            f = node.child_by_field_name("function")
            if f is not None and f.type in ("identifier", "scoped_identifier", "generic_function"):
                if f.type == "generic_function":
                    f = f.child_by_field_name("function")
                self._handler(rel, f, owner, label, refs, targets, seen)
            args = node.child_by_field_name("arguments")
            if args is not None:
                for a in args.named_children:
                    if a.type in ("identifier", "scoped_identifier", "closure_expression", "call_expression"):
                        self._handler(rel, a, owner, label, refs, targets, seen)

    def _method_router(self, node: Node, out: list[tuple[str, Node]]) -> None:
        """`get(h).post(h2)` -> [("GET", h), ("POST", h2)]."""
        if node.type != "call_expression":
            return
        f = node.child_by_field_name("function")
        args = node.child_by_field_name("arguments")
        if f is None or args is None:
            return
        if f.type == "field_expression":
            name = _t(f.child_by_field_name("field"))
            value = f.child_by_field_name("value")
            if value is not None:
                self._method_router(value, out)
        else:
            name = _t(f).split("::")[-1]
        if name in self.method_names and args.named_children:
            verb = name.replace("_service", "").upper()
            out.append(("ANY" if verb == "ON" else verb, args.named_children[-1]))
        elif name == "to" and f.type == "field_expression" and args.named_children:
            # actix-web: `web::get().to(handler)`, `web::route().to(handler)`
            value = f.child_by_field_name("value")
            vf = value.child_by_field_name("function") if value is not None and value.type == "call_expression" else None
            verb = _t(vf).split("::")[-1] if vf is not None and vf.type in ("identifier", "scoped_identifier") else ""
            if verb in self.method_names or verb == "route":
                out.append(("ANY" if verb == "route" else verb.upper(), args.named_children[-1]))
                self._actix = True

    def _actix_scope(self, rel: str, call: Node | None) -> str:
        """The path a builder chain starts with: `web::scope("/post").wrap(x)` or `web::resource("/x")` -> its path."""
        while call is not None and call.type == "call_expression":
            f = call.child_by_field_name("function")
            if f is None:
                return ""
            if f.type == "field_expression":
                call = f.child_by_field_name("value")
                continue
            if _t(f).split("::")[-1] in ("scope", "resource"):
                args = call.child_by_field_name("arguments")
                if args is not None and args.named_children:
                    return self._path(rel, args.named_children[0])
            return ""
        return ""

    def _actix_prefix(self, rel: str, node: Node) -> str:
        """Path prefix of an actix-web route: the scope or resource its own chain starts with, then the scope of
        every `.service(...)` it is nested in."""
        f = node.child_by_field_name("function")
        prefix = self._actix_scope(rel, f.child_by_field_name("value") if f is not None and f.type == "field_expression" else None)
        p = node.parent
        while p is not None and p.type not in ("function_item", "closure_expression"):
            if p.type == "arguments" and p.parent is not None and p.parent.type == "call_expression":
                pf = p.parent.child_by_field_name("function")
                if pf is not None and pf.type == "field_expression" and _t(pf.child_by_field_name("field")) == "service":
                    prefix = _join_path(self._actix_scope(rel, pf.child_by_field_name("value")), prefix)
            p = p.parent
        return prefix

    def _route(self, rel: str, node: Node, fname: str, owner: Fn | None, seen: set) -> None:
        args = node.child_by_field_name("arguments")
        if args is None:
            return
        pos = [a for a in args.named_children if a.type not in ("line_comment", "block_comment")]
        field = node.child_by_field_name("function").child_by_field_name("field")
        line = (field or node).start_point[0] + 1       # the `.route` of a builder chain, not where the chain starts
        if fname in self.route_names and len(pos) in (1, 2):
            path = self._path(rel, pos[0]) if len(pos) == 2 else ""
            pairs: list[tuple[str, Node]] = []
            self._actix = False
            self._method_router(pos[-1], pairs)
            if len(pos) == 1 and not self._actix:        # `.route(x)` with one argument is only actix's `resource("/x").route(web::get().to(h))`
                pairs = []
            if self._actix and pairs:
                path = _join_path(self._actix_prefix(rel, node), path) or "/"
            for verb, h in pairs:
                refs, targets = [], []
                self._handler(rel, h, owner, f"{verb} {path}", refs, targets, seen)
                if refs or targets:
                    self.ix.entries.append(Entry("http", _http_name(verb, path), rel, line, targets=targets,
                                                 pending=[(owner, r) for r in refs] if owner else [], decl=owner,
                                                 path=path, method=verb))
        elif fname in self.nest_names and len(pos) == 2 and owner is not None:
            prefix, ok = self.ix.consts.eval("rust", rel, _t(pos[0]))
            self._nest(owner, prefix if pos[0].type in ("string_literal", "raw_string_literal") or ok else None, pos[1])
        elif fname in self.merge_names and len(pos) == 1 and owner is not None:
            self._nest(owner, "", pos[0])
        elif fname in self.fallback_names and len(pos) == 1:
            refs, targets = [], []
            self._handler(rel, pos[0], owner, "fallback", refs, targets, seen)
            if owner is not None and (refs or targets) and not (owner.test):
                self.ix.entries.append(Entry("http", "ANY (fallback)", rel, line, targets=targets,
                                             pending=[(owner, r) for r in refs], decl=owner, path=None, method="ANY"))

    def _path(self, rel: str, node: Node) -> str:
        """A route path: a literal, a constant, or `&format!("{BASE}/x")` with constants filled in."""
        while node.type in ("reference_expression", "parenthesized_expression") and node.named_children:
            node = node.named_children[-1]
        if node.type in ("string_literal", "raw_string_literal", "scoped_identifier"):
            return self.ix.consts.eval("rust", rel, _t(node))[0]
        if node.type == "identifier":
            return self.ix.consts.eval("rust", rel, _t(node))[0] if self.ix.consts.lookup("rust", rel, _t(node)) else "…"
        if node.type == "macro_invocation" and _t(node.child_by_field_name("macro")) in ("format", "concat"):
            m = re.fullmatch(r'\w+!\s*\(\s*"((?:[^"\\]|\\.)*)"\s*,?\s*\)', _t(node), re.S)
            if m:
                def fill(mm: re.Match) -> str:
                    hit = self.ix.consts.lookup("rust", rel, mm.group(1))
                    return self.ix.consts.eval("rust", hit[0], hit[1])[0] if hit else mm.group(0)
                return re.sub(r"\{([A-Z][A-Z0-9_]*)\}", fill, m.group(1))
        return "…"

    def _nest(self, owner: Fn, prefix: str | None, node: Node) -> None:
        if node.type != "call_expression":
            return
        f = node.child_by_field_name("function")
        while f is not None and f.type == "field_expression":      # `routes::router().with_state(s)`
            inner = f.child_by_field_name("value")
            if inner is None or inner.type != "call_expression":
                return
            f = inner.child_by_field_name("function")
        if f is None or f.type not in ("identifier", "scoped_identifier"):
            return
        if f.type == "identifier":
            call = ("c", _t(f), "", node.start_point[0] + 1, -1)
        else:
            call = ("c", _t(f.child_by_field_name("name")), _t(f.child_by_field_name("path")).replace(" ", ""),
                    node.start_point[0] + 1, -1)
        self.ix.nests.append((owner, prefix, call))

    def _routes_macro(self, rel: str, node: Node, owner: Fn | None) -> None:
        """`routes!(a, module::b)`: the named handlers are routed (their #[utoipa::path] names them)."""
        tt = node.named_children[-1] if node.named_children else None
        text = _t(tt)[1:-1] if tt is not None else ""
        line = node.start_point[0] + 1
        for part in text.split(","):
            part = part.strip().replace(" ", "")
            if not re.fullmatch(r"[\w:]+", part):
                continue
            segs = part.split("::")
            e = Entry("http", "", rel, line, pending=[(owner, ("r", segs[-1], "::".join(segs[:-1]), line, -1))] if owner else [],
                      decl=owner, path=None, method="")
            e.tag = "routes!"
            self.ix.entries.append(e)

    def _spawn(self, rel: str, node: Node, callee: str, owner: Fn | None) -> None:
        """`tokio::spawn(run_loop(state))` or `tokio::spawn(async move { loop { ... } })`: a background job."""
        for rx, rule in self.call_rules:
            if not rx.search(callee):
                continue
            args = node.child_by_field_name("arguments")
            i = rule.get("handler", 0)
            if args is None or owner is None or i >= args.named_child_count:
                return
            a = args.named_children[i]
            line = node.start_point[0] + 1
            if a.type == "call_expression":
                f = a.child_by_field_name("function")
                if f is not None and f.type == "generic_function":
                    f = f.child_by_field_name("function")
                if f is None:
                    return
                if f.type == "identifier":
                    call = ("r", _t(f), "", line, -1)
                elif f.type == "scoped_identifier":
                    call = ("r", _t(f.child_by_field_name("name")), _t(f.child_by_field_name("path")).replace(" ", ""), line, -1)
                elif f.type == "field_expression":
                    call = ("c", _t(f.child_by_field_name("field")), "." + (_rust_chain(f.child_by_field_name("value")) or ""), line, -1)
                else:
                    return
                self.ix.entries.append(Entry(rule["kind"], call[1], rel, line, pending=[(owner, call)], decl=owner,
                                             loop_only=bool(rule.get("loop_only"))))
            elif a.type in ("async_block", "closure_expression") and self.loop_re is not None and self.loop_re.search(a.text):
                if owner.test:
                    return
                fn = self.add_fn(Fn(rel, "rust", "<spawned loop>", owner.symbol, owner.container, a, inline=True))
                e = Entry(rule["kind"], f"{owner.symbol} (spawned loop)", rel, line, targets=[fn])
                e.tag = "loop"
                self.ix.entries.append(e)
            return

    # -- resolution -----------------------------------------------------------
    def _module_files(self, rel: str, path: list[str], depth: int = 0) -> tuple[str, tuple[str, ...]] | None:
        """(crate root, module path) a `use`-style path points into, or None for an external crate."""
        if not path or depth > 6:
            return None
        root, here = self.crate_of[rel]
        head = path[0]
        if head == "crate":
            return self._canon(root, (), path[1:], depth)
        if head == "self":
            return self._canon(root, here, path[1:], depth)
        if head == "super":
            cur, rest = here, path
            while rest and rest[0] == "super":
                cur, rest = cur[:-1], rest[1:]
            return self._canon(root, cur, rest, depth)
        if head in self.crate_names:
            return self._canon(self.crate_names[head], (), path[1:], depth)
        used = self.uses.get(rel, {}).get(head)
        if used is not None and used[0] != head:
            return self._module_files(rel, used + path[1:], depth + 1)
        if (root, here + (head,)) in self.mods:
            return self._canon(root, here, path, depth)
        for g in self.globs.get(rel, ()):       # `use super::*` brings the parent's imports and modules in
            where = self._module_files(rel, g, depth + 1) if g and g[0] in ("super", "crate", "self") else None
            if where is None:
                continue
            f = self.mods.get(where)
            if f is None or f == rel:
                continue
            used = self.uses.get(f, {}).get(head)
            if used is not None and used[0] != head:
                return self._module_files(f, used + path[1:], depth + 1)
            if (where[0], where[1] + (head,)) in self.mods:
                return self._canon(where[0], where[1], path, depth)
            if self.globs.get(f):               # the parent itself has `use super::*`
                got = self._module_files(f, path, depth + 2)
                if got is not None:
                    return got
        if (root, (head,)) in self.mods:
            return self._canon(root, (), path, depth)
        return None

    def _canon(self, root: str, base: tuple[str, ...], rest: list[str], depth: int = 0) -> tuple[str, tuple[str, ...]] | None:
        """Walk module segments from `base`, following `pub use other_crate::module` re-exports."""
        cur = base
        for i, seg in enumerate(rest):
            if (root, cur + (seg,)) in self.mods:
                cur = cur + (seg,)
                continue
            f = self.mods.get((root, cur))
            used = self.uses.get(f, {}).get(seg) if f is not None else None
            if used is not None and depth < 6 and used != [seg]:
                return self._module_files(f, used + list(rest[i + 1:]), depth + 1)
            if f is not None and seg in self.inline_mods.get(f, ()):
                continue                            # `mod seg { pub use ...; }` in this file: its items are indexed with the file
            return root, cur + tuple(rest[i:])      # a path we cannot see
        return root, cur

    def _free_in(self, root: str, modpath: tuple[str, ...], name: str, depth: int = 0) -> list[Fn]:
        f = self.mods.get((root, modpath))
        if f is None and modpath:       # an inline module of the parent file
            f = self.mods.get((root, modpath[:-1]))
        if f is not None:
            hit = self.free[f].get(name)
            if hit:
                return [c for c in hit if not c.test] or hit
            if depth < 5:
                used = self.uses.get(f, {}).get(name)       # `pub use child::name`
                if used is not None and len(used) > 1:
                    where = self._module_files(f, used[:-1])
                    if where is not None and where != (root, modpath):
                        got = self._free_in(where[0], where[1], used[-1], depth + 1)
                        if got:
                            return got
                for g in self.globs.get(f, ()):             # `pub use child::*`
                    where = self._module_files(f, g)
                    if where is not None and where != (root, modpath):
                        got = self._free_in(where[0], where[1], name, depth + 1)
                        if got:
                            return got
        # declared by a macro or re-exported in a way we did not follow: unique under that module
        cands = [c for c in self.by_name.get(name, ()) if not c.container and not c.test
                 and self.crate_of[c.file][0] == root and self.crate_of[c.file][1][:len(modpath)] == modpath]
        return cands if len(cands) == 1 else []

    def _typed(self, fn: Fn, typ: str, name: str) -> list[Fn]:
        cands = self.by_type.get((typ, name))
        if not cands:
            return []
        if not fn.test:
            cands = [c for c in cands if not c.test] or cands
        same = [c for c in cands if c.file == fn.file]
        if same:
            return same[:3]
        root = self.crate_of[fn.file][0]
        near = [c for c in cands if self.crate_of[c.file][0] == root]
        if near:
            return near if len(near) <= 4 else []
        return cands if len(cands) <= 3 else []

    def resolve(self, fn, call):
        kind, name, qual, _line, nargs = call
        rel = fn.file
        if kind == "G":          # the trait methods of the type a generic handler was made for
            wanted = self.fn_bounds.get(qual) or ()
            found = [m for trait, m in self.trait_impls.get(name, ()) if trait in wanted]
            if not fn.test:
                found = [m for m in found if not m.test] or found
            return found
        if qual == "":
            f = fn
            while f is not None:
                g = self.lex_child(rel, f, name, containers=True)
                if g is not None:
                    return [g]
                f = f.lex
            local = self.free[rel].get(name)
            if local:
                if len(local) > 1 and not fn.test:
                    local = [c for c in local if not c.test] or local
                return local[:2]
            used = self.uses.get(rel, {}).get(name)
            if used is not None:
                where = self._module_files(rel, used[:-1])
                if where is None:
                    return []
                return self._free_in(where[0], where[1], used[-1])
            for g in self.globs.get(rel, ()):
                where = self._module_files(rel, g)
                if where is not None:
                    hit = self._free_in(where[0], where[1], name)
                    if hit:
                        return hit
            if kind == "r" or name in self.ix.ambiguous:
                return []
            root = self.crate_of[rel][0]
            cands = [c for c in self.by_name.get(name, ()) if not c.container and (fn.test or not c.test)
                     and self.crate_of[c.file][0] == root and (c.nparams == nargs or nargs < 0)]
            return cands if len(cands) == 1 else []
        if qual == ".self":
            if fn.container:
                hit = self._typed(fn, fn.container, name)
                if hit:
                    return hit
            return self.by_unique_name(fn, name, nargs, methods=True, same_file_max=1, scope=self._same_crate(rel))
        if qual.startswith("."):
            typ = self._chain_type(fn, qual[1:]) if len(qual) > 1 else None
            if typ:
                if typ not in self.known_types:
                    return []           # a library type (`Pool`, `Client`): not ours, whatever the method is called
                hit = self._typed(fn, typ, name)
                if hit:
                    return hit
            return self.by_unique_name(fn, name, nargs, methods=True, same_file_max=2, scope=self._same_crate(rel))
        segs = [s for s in qual.split("::") if s]
        last = _strip_generics(segs[-1]) if segs else ""
        if last == "Self":
            return self._typed(fn, fn.container, name) if fn.container else []
        if last[:1].isupper():
            return self._typed(fn, last, name)
        where = self._module_files(rel, segs)
        if where is None:
            return []
        return self._free_in(where[0], where[1], name)

    def _chain_type(self, fn: Fn, chain: str, depth: int = 0) -> str | None:
        """Type name of a receiver chain (`self.f:repo.m:pool`), or None when it cannot be told."""
        if depth > 4:
            return None
        steps = chain.split(".")
        head = steps[0]
        typ: str | None
        if head == "self":
            typ = fn.container or None
        elif head.startswith("v:"):
            scope, got = fn, None
            while scope is not None and got is None:
                if scope.extra is not None:
                    got = scope.extra["vars"].get(head[2:])
                scope = scope.lex
            if got is None:
                return None
            typ = got[1] if got[0] == "t" else self._chain_type(fn, got[1], depth + 1)
        elif head.startswith("c:"):
            path = head[2:].split("::")
            targets = self.resolve(fn, ("c", path[-1], "::".join(path[:-1]), 0, -1))
            typ = self._ret(targets)
        else:
            return None
        for step in steps[1:]:
            if not typ:
                return None
            if step.startswith("f:"):
                types = self.fields.get((typ, step[2:]))
                typ = next(iter(types)) if types and len(types) == 1 else None
            elif step.startswith("m:"):
                targets = self.by_type.get((typ, step[2:]), [])
                got = self._ret(targets)
                typ = typ if got == "Self" else got
            else:
                return None
        return typ or None

    @staticmethod
    def _ret(targets: list[Fn]) -> str | None:
        rets = {(t.container if t.extra["ret"] == "Self" else t.extra["ret"]) for t in targets if t.extra}
        return next(iter(rets)) if len(rets) == 1 else None

    def _same_crate(self, rel: str):
        root = self.crate_of[rel][0]
        return lambda c: self.crate_of[c.file][0] == root


# --------------------------------------------------------------------------- Go

def _go_sig(params: Node | None, result: Node | None) -> str:
    """A method's signature without names: parameter types, then result types, package qualifiers dropped
    (`(Context,int)->(*User,error)`). Enough to tell apart two methods that share a name and an arity."""
    def types(node: Node | None) -> list[str]:
        if node is None:
            return []
        if node.type != "parameter_list":
            return [_sig_type(_t(node))]
        out: list[str] = []
        for p in node.named_children:
            if p.type not in ("parameter_declaration", "variadic_parameter_declaration"):
                continue
            typ = p.child_by_field_name("type")
            names = [c for c in p.named_children if c.type == "identifier"]
            text = ("..." if p.type.startswith("variadic") else "") + _sig_type(_t(typ) if typ is not None else _t(p))
            out.extend([text] * max(1, len(names)))
        return out
    return "(" + ",".join(types(params)) + ")->(" + ",".join(types(result)) + ")"


_GO_BUILTIN = re.compile(r"^(?:\.\.\.|\*|\[\])*(?:string|bool|error|any|byte|rune|u?int(?:8|16|32|64)?|uintptr|float(?:32|64))$")


def _sig_fits(want: str, got: str | None) -> bool:
    """Can a method with signature `got` be the interface method `want`? The counts of parameters and results
    must agree, and a built-in type must face that same type. Two different named types may still be
    the same type (`type Resp = api.UserResponse`), so names alone never exclude."""
    if got is None or got == want:
        return True
    wp, _, wr = want.partition("->")
    gp, _, gr = got.partition("->")
    for w, g in ((wp, gp), (wr, gr)):
        ws, gs = _split_types(w), _split_types(g)
        if len(ws) != len(gs):
            return False
        for x, y in zip(ws, gs):
            if x != y and (_GO_BUILTIN.match(x) or _GO_BUILTIN.match(y)):
                return False
    return True


def _split_types(text: str) -> list[str]:
    text = text.strip()[1:-1]
    out, depth, cur = [], 0, ""
    for ch in text:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    return out + [cur] if cur else out


def _sig_type(text: str) -> str:
    text = re.sub(r"\s+", "", text).replace("interface{}", "any")
    return re.sub(r"\b[A-Za-z_]\w*\.(?=[A-Za-z_])", "", text)


def _go_type(text: str) -> str:
    """`*store.Store`, `[]Store`, `Store[T]` -> `store.Store` / `Store`."""
    text = text.strip()
    while text[:1] in "*&" or text.startswith("[]"):
        text = text[2:] if text.startswith("[]") else text[1:]
        text = text.strip()
    i = text.find("[")
    if i > 0:
        text = text[:i]
    return text if re.fullmatch(r"[\w.]+", text) else ""


# generated and hand-written test doubles: never the implementation a production call reaches
_GO_MOCK_PATH = re.compile(r"(^|/)(\w*mocks?|\w*fakes?|mock_\w+|fake_\w+)/|(^|/)(mock_[^/]*|[^/]*_mocks?|mocks?|[^/]*_fakes?|fakes?)\.go$")
_GO_MOCK_TYPE = re.compile(r"^(Mock|mock|Fake|fake)(?![a-z])|Mock$|Fake$")


class Go(Lang):
    name = "go"

    FN_RE = re.compile(rb"(?m)^func\s+(?:\([^)]*\)\s*)?(\w+)")

    def __init__(self, index, rules):
        super().__init__(index, rules)
        import tree_sitter_go
        self.language = Language(tree_sitter_go.language())
        self.parser = Parser(self.language)
        self.q = Query(self.language, """
            (function_declaration) @func
            (method_declaration) @func
            (call_expression) @call
            (import_spec) @imp
            (type_spec) @type
            (go_statement) @go
            (short_var_declaration) @svd
            (var_spec) @var
            (argument_list (identifier) @ref)
            (argument_list (selector_expression) @ref)
            (keyed_element (literal_element (identifier) @ref))
            (keyed_element (literal_element (selector_expression) @ref))
            (literal_value (literal_element (identifier) @ref))
            (literal_value (literal_element (selector_expression) @ref))
        """)
        self.call_rules = self._compile("call")
        named = [r["match"] for r in rules.get("call", []) if r["match"]]
        self.call_pre = re.compile("|".join(f"(?:{r})" for r in named) or r"\b\B")
        self.generic_rules = [(rx, r) for rx, r in self.call_rules if not r["match"]]
        self.group_names = set(rules.get("router", {}).get("group", []))
        self.combo_names = set(rules.get("router", {}).get("combo", []))
        self.test_fn = re.compile(rules.get("tests", {}).get("function", "^Test"))
        self.modules: list[tuple[str, str]] = []                   # (module path, dir)
        self.imports: dict[str, dict[str, str]] = {}               # file -> alias -> package dir
        self.ext_alias: dict[str, set[str]] = defaultdict(set)     # file -> aliases of packages outside the repo
        self.funcs: dict[str, dict[str, list[Fn]]] = defaultdict(lambda: defaultdict(list))        # dir -> name -> funcs
        self.methods: dict[tuple[str, str], dict[str, list[Fn]]] = defaultdict(lambda: defaultdict(list))  # (dir, type)
        self.structs: dict[tuple[str, str], dict[str, str]] = {}   # (dir, type) -> field -> type text
        self.embeds: dict[tuple[str, str], list[str]] = defaultdict(list)
        self.ifaces: dict[tuple[str, str], set[str]] = {}          # (dir, interface) -> method names
        self.returns: dict[int, str] = {}                          # fn id -> first result type
        self.pkg_name: dict[str, str] = {}
        self.pkg_vars: dict[tuple[str, str], str] = {}             # (dir, package-level var) -> type text
        self.pkg_var_file: dict[tuple[str, str], str] = {}         # (dir, package-level var made by a call or a literal) -> file
        self.dir_alias: dict[tuple[str, str], str] = {}            # (dir, import alias) -> package dir, first file wins
        self.test_support: set[str] = set()                        # files that import "testing"
        self.iface_embeds: dict[tuple[str, str], list[str]] = defaultdict(list)   # (dir, interface) -> embedded type texts
        self.params: dict[int, frozenset[str]] = {}                # fn id -> its parameter and receiver names
        self._iface_sets: dict[tuple[str, str], frozenset[str]] = {}
        self._name_sets: dict[tuple[str, str], frozenset[str] | None] = {}
        self._embedded_in: dict[tuple[str, str], list[tuple[str, str]]] | None = None
        self._dispatch_memo: dict[tuple, list[Fn]] = {}
        self.iface_sigs: dict[tuple, str] = {}      # ((package dir, interface), method) -> signature
        self.sigs: dict[int, str] = {}              # method id -> signature
        self.dir_types: dict[str, list[tuple[str, str]]] = defaultdict(list)   # dir -> (dir, type) keys of `methods`
        self._imported_dirs: dict[str, set[str]] = {}              # file -> dirs it imports, plus its own

    def prescan(self, rel, src):
        for m in self.FN_RE.finditer(src):
            self.fn_names.add(m.group(1).decode())
        d = os.path.dirname(rel)
        if d not in self.pkg_name:
            m = re.search(rb"(?m)^package\s+(\w+)", src)
            if m:
                self.pkg_name[d] = m.group(1).decode().removesuffix("_test")
        if not self.modules:
            for dirpath in {""} | {"/".join(p.split("/")[:i]) for p in self.ix.files_seen if p.endswith(".go")
                                   for i in range(1, min(4, p.count("/") + 1))}:
                try:
                    text = (self.ix.root / dirpath / "go.mod").read_text(errors="replace")
                except OSError:
                    continue
                m = re.search(r"(?m)^module\s+(\S+)", text)
                if m:
                    self.modules.append((m.group(1), dirpath))
            self.modules.sort(key=lambda t: -len(t[0]))
            if not self.modules:
                self.modules.append(("\0", ""))

    def _pkg_singleton(self, d: str, rel: str, node: Node) -> None:
        """`var Users = newUserService()` / `var Users = &userService{}` at package level: the variable's type is what the
        constructor of its own package returns, or the literal's type."""
        names = [c for c in node.named_children if c.type == "identifier"]
        value = node.child_by_field_name("value")
        if len(names) != 1 or value is None or value.named_child_count != 1:
            return
        rhs = value.named_children[0]
        if rhs.type == "unary_expression" and rhs.named_children:
            rhs = rhs.named_children[-1]
        if rhs.type == "composite_literal":
            self.pkg_vars[(d, _t(names[0]))] = _go_type(_t(rhs.child_by_field_name("type")))
        elif rhs.type == "call_expression":
            cf = rhs.child_by_field_name("function")
            if cf is not None and cf.type == "identifier":
                self.pkg_vars[(d, _t(names[0]))] = "call:" + _t(cf)
        self.pkg_var_file[(d, _t(names[0]))] = rel

    def _pkg_var_type(self, d: str, name: str):
        """Type of package `d`'s variable `name`, read from outside the package (`services.Users.Get(id)`)."""
        t = self.pkg_vars.get((d, name))
        if not t or t.startswith(("chain:", "sel:")) or t == "func":
            return None
        rel = self.pkg_var_file.get((d, name), "")
        if t.startswith("call:"):
            made = [c for c in self.funcs[d].get(t[5:], []) if not c.test]
            rts = {self.returns.get(c.id, "") for c in made}
            if len(rts) != 1:
                return None
            t, rel = next(iter(rts)), made[0].file
        return self._named(d, rel, t) if t and rel else None

    def _import_dir(self, path: str) -> str | None:
        for mod, d in self.modules:
            if path == mod:
                return d
            if path.startswith(mod + "/"):
                return (d + "/" if d else "") + path[len(mod) + 1:]
        return None

    def parse(self, rel, src):
        tree = self.parser.parse(src)
        if TREE_HOOK is not None:
            TREE_HOOK(self.name, self.language, rel, src, tree)
        caps = QueryCursor(self.q).captures(tree.root_node)
        d = os.path.dirname(rel)
        is_test = rel.endswith("_test.go") or is_test_path(rel)
        imports = self.imports.setdefault(rel, {})
        for node in caps.get("imp", []):
            path = _t(node.child_by_field_name("path")).strip('"`')
            if path == "testing":
                self.test_support.add(rel)      # a helper for tests outside a _test.go file: it wires up no real entry point
            alias_node = node.child_by_field_name("name")
            target = self._import_dir(path)
            alias = _t(alias_node) if alias_node is not None else ""
            if target is None:
                self.ext_alias[rel].add(alias or re.sub(r"^(go-|golang-)|(-go|\.go)$", "", path.rstrip("/").split("/")[-1] if not re.fullmatch(r"v\d+", path.split("/")[-1]) else path.split("/")[-2]))
                continue
            if alias in ("_", "."):
                continue
            imports[alias or self.pkg_name.get(target) or path.split("/")[-1]] = target
            if not alias:
                imports.setdefault(path.split("/")[-1], target)
        for alias, target in imports.items():
            self.dir_alias.setdefault((d, alias), target)
        for node in caps.get("type", []):
            name = _t(node.child_by_field_name("name"))
            typ = node.child_by_field_name("type")
            if typ is None:
                continue
            if typ.type == "interface_type":
                self.ifaces.setdefault((d, name), set()).update(re.findall(r"(?m)^\s*([A-Za-z_]\w*)\s*\(", _t(typ)))
                for el in typ.named_children:
                    if el.type in ("method_elem", "method_spec"):
                        mname = _t(el.child_by_field_name("name"))
                        if mname:
                            self.iface_sigs[((d, name), mname)] = _go_sig(el.child_by_field_name("parameters"),
                                                                           el.child_by_field_name("result"))
                for el in typ.named_children:       # `interface { querier; io.Closer; Ping() }`: the embedded ones
                    if el.type in ("type_elem", "constraint_elem", "type_identifier", "qualified_type", "interface_type_name"):
                        emb = _go_type(_t(el))
                        if emb:
                            self.iface_embeds[(d, name)].append(emb)
            elif typ.type == "struct_type":
                fields: dict[str, str] = {}
                for fl in typ.named_children:
                    if fl.type != "field_declaration_list":
                        continue
                    for fd in fl.named_children:
                        if fd.type != "field_declaration":
                            continue
                        ft = fd.child_by_field_name("type")
                        names = [c for c in fd.named_children if c.type == "field_identifier"]
                        ttext = _go_type(_t(ft)) if ft is not None else ""
                        if not names and ttext:
                            self.embeds[(d, name)].append(ttext)
                            fields.setdefault(ttext.split(".")[-1], ttext)
                        for n in names:
                            fields[_t(n)] = ttext
                self.structs.setdefault((d, name), {}).update(fields)
        for node in caps.get("var", []):
            if node.parent is not None and node.parent.parent is not None and node.parent.parent.type == "source_file" or \
                    (node.parent is not None and node.parent.type == "var_spec_list"):
                typ = node.child_by_field_name("type")
                if typ is not None:
                    for n in node.named_children:
                        if n.type == "identifier":
                            self.pkg_vars[(d, _t(n))] = _go_type(_t(typ))
                else:
                    decl = node.parent if node.parent.type == "var_declaration" else node.parent.parent
                    if decl is not None and decl.parent is not None and decl.parent.type == "source_file":
                        self._pkg_singleton(d, rel, node)
        for node in sorted(caps.get("func", []), key=lambda n: n.start_byte):
            name = _t(node.child_by_field_name("name"))
            recv = node.child_by_field_name("receiver")
            container, symbol, vars_ = "", name, {}
            if recv is not None:
                for p in recv.named_children:
                    typ = p.child_by_field_name("type")
                    if typ is None:
                        continue
                    raw = _t(typ)
                    container = _go_type(raw)
                    symbol = f"(*{container}).{name}" if raw.strip().startswith("*") else f"{container}.{name}"
                    rn = p.child_by_field_name("name")
                    if rn is not None:
                        vars_[_t(rn)] = container
            nparams = 0
            params = node.child_by_field_name("parameters")
            variadic = False
            if params is not None:
                for p in params.named_children:
                    if p.type == "variadic_parameter_declaration":
                        variadic = True
                        continue
                    if p.type != "parameter_declaration":
                        continue
                    typ = p.child_by_field_name("type")
                    names = [c for c in p.named_children if c.type == "identifier"]
                    nparams += max(1, len(names))
                    ttext = _go_type(_t(typ)) if typ is not None else ""
                    for n in names:
                        vars_[_t(n)] = ttext if typ is not None and typ.type != "function_type" else "func"
            fn_test = is_test
            fn = self.add_fn(Fn(rel, "go", name, symbol, container, node, method=bool(container),
                                nparams=-1 if variadic else nparams, test=fn_test))
            fn.extra = vars_
            self.params[fn.id] = frozenset(vars_)
            res = node.child_by_field_name("result")
            if container:
                self.sigs[fn.id] = _go_sig(params, res)
            if res is not None:
                rt = res
                if res.type == "parameter_list" and res.named_children:
                    first = res.named_children[0]
                    rt = first.child_by_field_name("type") or first
                self.returns[fn.id] = _go_type(_t(rt))
            if container:
                if (d, container) not in self.methods:
                    self.dir_types[d].append((d, container))
                self.methods[(d, container)][name].append(fn)
            else:
                self.funcs[d][name].append(fn)
            line = node.start_point[0] + 1
            if not container:
                if is_test and rel.endswith("_test.go") and self.test_fn.search(name):
                    self.ix.entries.append(Entry("test", f"{rel}::{name}", rel, line, targets=[fn]))
                elif name == "main" and self.pkg_name.get(d) == "main" and not is_test:
                    self.ix.entries.append(Entry("main", f"main {d or rel}", rel, line, targets=[fn]))
        calls = caps.get("call", [])
        regs = []
        for node in calls:
            f = node.child_by_field_name("function")
            if f is None:
                continue
            text = _t(f) if f.end_byte - f.start_byte < 120 else ""
            if not text and f.type == "selector_expression" and f.child_by_field_name("operand").type == "call_expression":
                text = "x." + _t(f.child_by_field_name("field"))    # chi `r.With(mw(\n...\n)).Get("/x", h)`: the method decides
            if text and (self.call_pre.search(text) or text.rpartition(".")[2] in self.group_names):
                regs.append((node, text, True))
            elif self.combo_names and self._combo(f) is not None:      # `m.Combo("/x").Get(a).<newline>Post(b)`
                regs.append((node, "combo", True))
            elif self.generic_rules:
                args = node.child_by_field_name("arguments")
                if args is not None and args.named_child_count >= 2:
                    a0 = args.named_children[0]
                    if a0.type in ("interpreted_string_literal", "binary_expression") and a0.text[:1] == b'"' and \
                            a0.text[1:8].split(b" ")[0] in (b"GET", b"POST", b"PUT", b"PATCH", b"DELETE", b"HEAD", b"OPTIONS"):
                        regs.append((node, text, False))
        self.link(rel, src)
        if b"Method" in src:
            self._route_rows(rel, tree.root_node, is_test)
        pend = []
        for node, text, named in regs:
            pend.append(self._registration(rel, node, text, named))
        for node in caps.get("go", []):
            call = node.named_children[0] if node.named_children else None
            if call is not None and call.type == "call_expression":
                pend.append(self._go_stmt(rel, call))
        if any(pend):
            self.link(rel, src)
        at = self.ix.at_byte
        reg_args = {id_ for p in pend if p for id_ in p}
        for node in caps.get("svd", []) + caps.get("var", []):
            owner = at(rel, node.start_byte)
            if owner is None or owner.extra is None and not owner.inline:
                continue
            target = owner
            while target is not None and target.extra is None:
                target = target.lex
            if target is None:
                continue
            if node.type == "var_spec":
                typ = node.child_by_field_name("type")
                if typ is not None:
                    for n in node.named_children:
                        if n.type == "identifier":
                            target.extra.setdefault(_t(n), _go_type(_t(typ)))
                continue
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            if left is None or right is None or not left.named_children or not right.named_children:
                continue
            for other in left.named_children[1:]:
                if other.type == "identifier":
                    target.extra.setdefault(_t(other), "")
            lhs, rhs = left.named_children[0], right.named_children[0]
            if lhs.type != "identifier":
                continue
            target.extra.setdefault(_t(lhs), "")
            nm = _t(lhs)
            if rhs.type == "unary_expression" and rhs.named_children:
                rhs = rhs.named_children[-1]
            if rhs.type == "composite_literal":
                target.extra[nm] = _go_type(_t(rhs.child_by_field_name("type")))
            elif rhs.type == "call_expression":
                cf = rhs.child_by_field_name("function")
                # a builder chain: `handlers.NewUserHandler(db).WithLogger(log)`: the constructor, then each method
                inner, methods = rhs, []
                while inner.type == "call_expression":
                    f = inner.child_by_field_name("function")
                    op = f.child_by_field_name("operand") if f is not None and f.type == "selector_expression" else None
                    if op is None or op.type != "call_expression":
                        break
                    methods.append(_t(f.child_by_field_name("field")))
                    inner = op
                icf = inner.child_by_field_name("function") if methods else None
                if icf is not None and icf.end_byte - icf.start_byte < 80:
                    target.extra[nm] = "chain:" + _t(icf) + "|" + ",".join(reversed(methods))
                elif cf is not None and cf.end_byte - cf.start_byte < 80:
                    target.extra[nm] = "call:" + _t(cf)
            elif rhs.type == "func_literal":
                target.extra[nm] = "func"
            elif rhs.type == "selector_expression" and rhs.end_byte - rhs.start_byte < 80:
                target.extra[nm] = "sel:" + _t(rhs)
        names = self.fn_names
        for node in caps.get("ref", []):
            if node.id in reg_args:
                continue
            if node.type == "identifier":
                name = _t(node)
                if name not in names:
                    continue
                # the field name in `T{New: value}` is not a reference to a function called New
                holder = node.parent
                if holder is not None and holder.type == "literal_element" and holder.parent is not None \
                        and holder.parent.type == "keyed_element":
                    key = holder.parent.child_by_field_name("key")
                    if key is not None and key.id == holder.id:
                        continue
                qual = ""
            else:
                name = _t(node.child_by_field_name("field"))
                if name not in names:
                    continue
                op = node.child_by_field_name("operand")
                if op is None or op.end_byte - op.start_byte > 80:
                    continue
                qual = _t(op)
            owner = at(rel, node.start_byte)
            if owner is not None:
                owner.calls.append(("r", name, qual, node.start_point[0] + 1, -1))
        for node in calls:
            f = node.child_by_field_name("function")
            if f is None:
                continue
            ft = f.type
            if ft == "identifier":
                name, qual = _t(f), ""
            elif ft == "selector_expression":
                name = _t(f.child_by_field_name("field"))
                op = f.child_by_field_name("operand")
                if op is None:
                    continue
                while op.type in ("parenthesized_expression", "unary_expression") and op.named_children:
                    op = op.named_children[-1]          # (&T{...}).run()
                if op.type in ("identifier", "selector_expression") and op.end_byte - op.start_byte < 80:
                    qual = _t(op)
                elif op.type == "call_expression":
                    cf = op.child_by_field_name("function")
                    qual = "call:" + _t(cf) if cf is not None and cf.end_byte - cf.start_byte < 80 else "?"
                elif op.type == "composite_literal":
                    qual = "lit:" + _go_type(_t(op.child_by_field_name("type")))
                else:
                    qual = "?"
            else:
                continue
            if name not in names:
                continue
            owner = at(rel, node.start_byte)
            if owner is None:
                continue
            args = node.child_by_field_name("arguments")
            owner.calls.append(("c", name, qual, node.start_point[0] + 1, args.named_child_count if args is not None else -1))

    _ROW_METHOD = re.compile(r"^(?:http\.Method(\w+)|\"(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\")$")
    _ROW_KEYS = {"method": "method", "verb": "method", "httpmethod": "method",
                 "path": "path", "pattern": "path", "endpoint": "path", "route": "path", "url": "path", "uri": "path",
                 "handler": "handler", "handlerfunc": "handler", "handle": "handler", "func": "handler", "fn": "handler",
                 "action": "handler"}

    def _route_rows(self, rel: str, root: Node, is_test: bool) -> None:
        """A route declared as a row of a table, mounted by a loop elsewhere (`{Method: http.MethodGet, Pattern:
        "/x", Handler: h.list}` in a slice of structs a router ranges over): one http entry point per row. The prefix
        the table is mounted under is not followed (`…/x`)."""
        stack = [root]
        while stack:
            n = stack.pop()
            stack.extend(n.named_children)
            if n.type != "literal_value":
                continue
            row: dict[str, Node] = {}
            for kv in n.named_children:
                if kv.type != "keyed_element" or kv.named_child_count < 2:
                    continue
                key = _t(kv.named_children[0]).lower()
                val = kv.named_children[1]
                val = val.named_children[0] if val.type == "literal_element" and val.named_children else val
                role = self._ROW_KEYS.get(key)
                if role:
                    row[role] = val
            m = self._ROW_METHOD.match(_t(row["method"])) if "method" in row else None
            h = row.get("handler")
            if m is None or h is None:
                continue
            method = (m.group(1) or m.group(2)).upper()
            path = ""
            if "path" in row:
                path, _ok = self.ix.consts.eval("go", rel, _t(row["path"]))
            line = n.start_point[0] + 1
            owner = self.ix.at_byte(rel, n.start_byte)
            if h.type == "func_literal":
                targets = [self.add_fn(Fn(rel, "go", "<func>", owner.symbol if owner else "", owner.container if owner else "",
                                          h, inline=True, test=is_test))]
                pending = []
            elif h.type == "identifier":
                targets, pending = [], [(owner, ("r", _t(h), "", line, -1))]
            elif h.type == "selector_expression":
                op = h.child_by_field_name("operand")
                targets, pending = [], [(owner, ("r", _t(h.child_by_field_name("field")), _t(op), line, -1))]
            else:
                continue
            if owner is None and pending:
                continue
            full = _join_path("…", path) if path else "…"
            self.ix.entries.append(Entry("http", _http_name(method, full), rel, line, targets=targets, pending=pending,
                                         decl=owner, path=full, method=method))

    def _handler(self, rel: str, node: Node, owner: Fn | None, refs: list, targets: list, seen: set) -> None:
        line = node.start_point[0] + 1
        t = node.type
        seen.add(node.id)
        if t == "identifier":
            refs.append(("r", _t(node), "", line, -1))
        elif t == "selector_expression":
            op = node.child_by_field_name("operand")
            if op is not None and op.end_byte - op.start_byte < 80:
                refs.append(("r", _t(node.child_by_field_name("field")), _t(op), line, -1))
        elif t == "func_literal":
            targets.append(self.add_fn(Fn(rel, "go", "<func>", owner.symbol if owner else "", owner.container if owner else "",
                                          node, inline=True, test=owner.test if owner else False)))
        elif t == "call_expression":
            f = node.child_by_field_name("function")
            if f is not None:
                self._handler(rel, f, owner, refs, targets, seen)
            args = node.child_by_field_name("arguments")
            if args is not None:
                for a in args.named_children:
                    if a.type in ("identifier", "selector_expression", "func_literal", "call_expression", "unary_expression"):
                        self._handler(rel, a, owner, refs, targets, seen)
        elif t == "unary_expression" and node.named_children:      # &Activities{...}
            self._handler(rel, node.named_children[-1], owner, refs, targets, seen)
        elif t == "composite_literal":
            typ = node.child_by_field_name("type")
            if typ is not None:
                refs.append(("s", _go_type(_t(typ)), "", line, -1))
        elif t == "parenthesized_expression" and node.named_children:
            self._handler(rel, node.named_children[0], owner, refs, targets, seen)

    def _params(self, owner: Fn | None) -> frozenset[str]:
        """Parameter names of the function around a registration: `baseURL` there is not a constant elsewhere."""
        while owner is not None and owner.extra is None:
            owner = owner.lex
        return self.params.get(owner.id, frozenset()) if owner is not None else frozenset()

    def _prefix(self, rel: str, node: Node, recv: str, owner: Fn | None) -> str:
        """Path prefix from enclosing `r.Route("/p", func(...){})` blocks and `g := r.Group("/p")` variables."""
        prefix = ""
        unknown = self._params(owner)
        p = node.parent
        while p is not None and p.type not in ("function_declaration", "method_declaration"):
            if p.type == "func_literal":
                call = p.parent.parent if p.parent is not None else None
                if call is not None and call.type == "call_expression":
                    f = call.child_by_field_name("function")
                    if f is not None and f.type == "selector_expression" and _t(f.child_by_field_name("field")) in self.group_names:
                        args = call.child_by_field_name("arguments")
                        if args is not None and args.named_children and args.named_children[0] is not p:
                            prefix = _join_path(self.ix.consts.eval("go", rel, _t(args.named_children[0]), unknown=unknown)[0], prefix)
            p = p.parent
        scope = owner
        while scope is not None and scope.extra is None:
            scope = scope.lex
        seen = 0
        while scope is not None and recv and seen < 4:
            src = (scope.extra or {}).get("grp:" + recv)
            if src is None:
                break
            prefix = _join_path(src[1], prefix)
            recv = src[0]
            seen += 1
        return prefix

    _VERBS = {"Get", "Post", "Put", "Delete", "Patch", "Head", "Options", "Any"}

    def _combo(self, f: Node | None) -> Node | None:
        """The `m.Combo("/path")` call a verb is chained on: `m.Combo("/x").Get(list).Post(create)` (macaron,
        Gitea's router, flamego). The path is the Combo's argument; each verb call names handlers only."""
        if f is None or f.type != "selector_expression" or _t(f.child_by_field_name("field")) not in self._VERBS:
            return None
        op = f.child_by_field_name("operand")
        while op is not None and op.type == "call_expression":
            cf = op.child_by_field_name("function")
            if cf is None or cf.type != "selector_expression":
                return None
            if _t(cf.child_by_field_name("field")) in self.combo_names:
                return op
            op = cf.child_by_field_name("operand")
        return None

    def _combo_route(self, rel: str, node: Node, f: Node, combo: Node, pos: list[Node], owner: Fn | None):
        cargs = combo.child_by_field_name("arguments")
        first = [a for a in cargs.named_children if a.type != "comment"][:1] if cargs is not None else []
        path = self.ix.consts.eval("go", rel, _t(first[0]), unknown=self._params(owner))[0] if first else ""
        refs, targets, seen = [], [], set()
        for h in pos:
            self._handler(rel, h, owner, refs, targets, seen)
        if not refs and not targets:
            return None
        verb = _t(f.child_by_field_name("field"))
        method = "" if verb == "Any" else verb.upper()
        recv = _t(combo.child_by_field_name("function").child_by_field_name("operand"))
        name = _http_name(method, _join_path(self._prefix(rel, node, recv, owner), path))
        line = f.child_by_field_name("field").start_point[0] + 1
        self.ix.entries.append(Entry("http", name, rel, line, targets=targets, pending=[(owner, r) for r in refs] if owner else [],
                                     decl=owner, path=path, method=method))
        return seen

    def _registration(self, rel: str, node: Node, text: str, named: bool):
        owner = self.ix.at_byte(rel, node.start_byte)
        args = node.child_by_field_name("arguments")
        if args is None or rel in self.test_support:
            return None
        pos = [a for a in args.named_children if a.type != "comment"]
        f = node.child_by_field_name("function")
        if self.combo_names:
            combo = self._combo(f)
            if combo is not None:
                return self._combo_route(rel, node, f, combo, pos, owner)
        field = f.child_by_field_name("field") if f is not None and f.type == "selector_expression" else None
        line = (field or node).start_point[0] + 1
        recv = _t(f.child_by_field_name("operand")) if f is not None and f.type == "selector_expression" else ""
        with_ = re.match(r"(\w+)\.With\(", recv)
        if with_:       # chi `g.With(mw).Get(...)`: the routes are still `g`'s, under its prefix
            recv = with_.group(1)
        # `g := r.Group("/api")`: remember the prefix on the variable
        if f is not None and f.type == "selector_expression" and _t(f.child_by_field_name("field")) in self.group_names:
            p = node.parent
            while p is not None and p.type in ("expression_list", "call_expression", "selector_expression"):
                p = p.parent
            if p is not None and p.type in ("short_var_declaration", "assignment_statement") and pos:
                left = p.child_by_field_name("left")
                scope = owner
                while scope is not None and scope.extra is None:
                    scope = scope.lex
                if left is not None and left.named_children and scope is not None:
                    scope.extra["grp:" + _t(left.named_children[0])] = (
                        recv, self.ix.consts.eval("go", rel, _t(pos[0]), unknown=self._params(owner))[0])
        chain = ""
        if node.parent is not None and node.parent.type == "selector_expression" and node.parent.parent is not None:
            chain = _t(node.parent.parent)[-200:]
        for rx, rule in (self.call_rules if named else self.generic_rules):
            if named and not rule["match"]:
                continue
            m = rx.search(text)
            if not m:
                continue
            hit = apply_rule(self, rel, rule, m, pos, {}, chain_text=chain or _t(node)[:300], unknown=self._params(owner))
            if hit is None or not hit.handlers:
                continue
            refs, targets, seen = [], [], set()
            each = "method" if rule.get("each_method") else ""
            for h in hit.handlers:
                if not each:
                    self._handler(rel, h, owner, refs, targets, seen)
                if rule.get("structs"):
                    # the value registered: a variable, a field (`s.handler`), `&T{}` or what a constructor returns
                    while h.type in ("unary_expression", "parenthesized_expression") and h.named_children:
                        h = h.named_children[-1]
                    if h.type in ("identifier", "selector_expression") and h.end_byte - h.start_byte < 80:
                        refs.append(("t", _t(h), "", line, -1))
                    elif h.type == "call_expression" and each:
                        cf = h.child_by_field_name("function")
                        if cf is not None and cf.end_byte - cf.start_byte < 80:
                            refs.append(("T", _t(cf), "", line, -1))
                    elif h.type == "composite_literal" and each:
                        refs.append(("s", _go_type(_t(h.child_by_field_name("type"))), "", line, -1))
            if not refs and not targets:
                continue
            name = hit.name
            only = None
            if each:
                # `pb.RegisterFooServer(srv, impl)`: the methods of the generated `FooServer` interface, when it is in the repo
                service = m.group(1) if m.lastindex else ""
                name = f"{hit.method or 'ANY'} {service}".strip()
                pkg = self.imports.get(rel, {}).get(text.rpartition(".")[0]) if "." in text else _dirname(rel)
                if pkg is not None:
                    only = (lambda key=(pkg, f"{service}{rule.get('each_interface', '')}"):
                            self._iface_methods(key) if key in self.ifaces else None)
            elif hit.kind == "http":
                name = _http_name(hit.method, hit.path or "")
                pre = self._prefix(rel, node, recv, owner)
                if pre and hit.path == "":
                    name = _http_name(hit.method, pre)      # `orgs.GET("", h)`: the group's own route
                elif pre:
                    verb, _, path = name.partition(" ")
                    name = f"{verb} {_join_path(pre, path)}"
            opt = rule.get("name_option")
            if opt:
                mm = re.search(r"\b" + opt + r"\s*:\s*([^,}\n]+)", _t(node))
                if mm:
                    value, ok = self.ix.consts.eval("go", rel, mm.group(1))
                    if ok and value and "…" not in value:
                        name = value
            e = Entry(hit.kind, name, rel, line, targets=targets, pending=[(owner, r) for r in refs] if owner else [],
                      decl=owner, path=hit.path, method=hit.method, loop_only=bool(rule.get("loop_only")),
                      structs=bool(rule.get("structs")))
            e.each, e.only = each, only
            self.ix.entries.append(e)
            return seen
        return None

    def _go_stmt(self, rel: str, call: Node):
        rules = [(rx, r) for rx, r in self.call_rules if r["match"] and rx.fullmatch("go")]
        if not rules:
            return None
        rule = rules[0][1]
        owner = self.ix.at_byte(rel, call.start_byte)
        f = call.child_by_field_name("function")
        if f is None or owner is None:
            return None
        line = call.start_point[0] + 1
        if f.type == "func_literal":
            if self.loop_re is not None and self.loop_re.search(f.text):
                fn = self.add_fn(Fn(rel, "go", "<go func>", owner.symbol, owner.container, f, inline=True, test=owner.test))
                e = Entry(rule["kind"], f"{owner.symbol} (goroutine)", rel, line, targets=[fn])
                e.tag = "loop"
                self.ix.entries.append(e)
                return {f.id}
            return None
        refs, targets, seen = [], [], set()
        self._handler(rel, f, owner, refs, targets, seen)
        if refs:
            self.ix.entries.append(Entry(rule["kind"], refs[0][1], rel, line, pending=[(owner, r) for r in refs], decl=owner,
                                         loop_only=True))
        return None

    # -- resolution -----------------------------------------------------------
    def _type_of(self, fn: Fn, expr: str, depth: int = 0) -> tuple[str, str] | None | bool:
        """(package dir, type name) of an expression; False = a type outside the repo; None = unknown."""
        if depth > 5:
            return None
        d = _dirname(fn.file)
        scope = fn
        while scope is not None and scope.extra is None:
            scope = scope.lex
        vars_ = scope.extra if scope is not None else {}
        if "." not in expr:
            t = vars_.get(expr)
            if t is None:
                t = self.pkg_vars.get((d, expr))
                if t is None:
                    return None
            if t.startswith("call:"):
                return self._type_of_value(fn, t, vars_, depth)
            if t.startswith("chain:"):
                # what the constructor returns, then what each chained method returns on it (a builder returns its own type)
                head, _, meths = t[6:].partition("|")
                typ = self._type_of_value(fn, "call:" + head, vars_, depth)
                for m in [x for x in meths.split(",") if x]:
                    if not typ:
                        return typ
                    rts = {(c.file, self.returns.get(c.id, "")) for c in self._methods_of(typ, m)}
                    if len(rts) != 1:
                        return None
                    rf, rt = next(iter(rts))
                    typ = self._named(_dirname(rf), rf, rt) if rt else None
                return typ
            if t.startswith("sel:"):
                return self._type_of(fn, t[4:], depth + 1)
            if t in ("func", ""):
                return None
            return self._named(d, fn.file, t)
        head, _, field = expr.rpartition(".")
        if head in self.imports.get(fn.file, {}) and head not in vars_:
            return self._pkg_var_type(self.imports[fn.file][head], field)
        base = self._type_of(fn, head, depth + 1)
        if not base:
            return base
        ft = self._field(base, field)
        if ft is None:
            return None
        owner_file = next((f.file for ms in self.methods.get(base, {}).values() for f in ms), None)
        return self._named(base[0], owner_file or fn.file, ft, strict_dir=base[0])

    def _type_of_value(self, fn: Fn, t: str, vars_: dict, depth: int):
        """The type a `call:f` value has: what the one function it can call returns."""
        head = t[5:].split(".")[0]
        if "." in t[5:] and head in self.ext_alias.get(fn.file, ()) and head not in vars_:
            return False        # `workflow.NewSelector(ctx)`: whatever a library returns is a library type
        targets = self.resolve(fn, ("c", t[5:].split(".")[-1], ".".join(t[5:].split(".")[:-1]), 0, -1), depth + 1)
        rts = {(_dirname(c.file), self.returns.get(c.id, "")) for c in targets}
        if len(rts) != 1:
            return None
        rd, rt = next(iter(rts))
        return self._named(rd, targets[0].file, rt) if rt else None

    def _field(self, typ: tuple[str, str], field: str, depth: int = 0) -> str | None:
        fields = self.structs.get(typ)
        if fields is None:
            return None
        if field in fields:
            return fields[field]
        if depth < 2:
            for emb in self.embeds.get(typ, ()):
                if "." not in emb:
                    got = self._field((typ[0], emb), field, depth + 1)
                    if got is not None:
                        return got
        return None

    def _named(self, d: str, file: str, text: str, strict_dir: str | None = None):
        if not text:
            return None
        if "." in text:
            alias, _, name = text.partition(".")
            target = self.imports.get(file, {}).get(alias)
            if target is None:
                # the type was declared in another file of package `d`: look the alias up there
                target = self.dir_alias.get((d, alias))
            if target is None:
                return False
            return (target, name)
        if text in ("string", "int", "int64", "bool", "error", "any", "byte", "float64", "uint64", "int32", "uint32"):
            return False
        return (strict_dir if strict_dir is not None else d, text)

    def _methods_of(self, typ: tuple[str, str], name: str, depth: int = 0) -> list[Fn]:
        hit = self.methods.get(typ, {}).get(name)
        if hit:
            return hit
        if depth < 3:
            for emb in self.embeds.get(typ, ()):
                sub = (typ[0], emb) if "." not in emb else None
                if sub is None:
                    alias, _, tname = emb.partition(".")
                    target = self.dir_alias.get((typ[0], alias))
                    if target is not None:
                        sub = (target, tname)
                if sub is not None:
                    got = self._methods_of(sub, name, depth + 1)
                    if got:
                        return got
        return []

    def resolve(self, fn, call, depth: int = 0):
        kind, name, qual, _line, nargs = call
        rel = fn.file
        d = _dirname(rel)
        if kind == "s":         # a struct value registered as a whole: its exported methods
            typ = self._named(d, rel, name)
            return self._exported(fn, typ) if typ else []
        if kind == "t":         # a variable or field holding such a struct
            typ = self._type_of(fn, name)
            return self._exported(fn, typ) if typ else []
        if kind == "T":         # what a constructor call returns: `NewServer(db)`
            made = self.resolve(fn, ("c", name.split(".")[-1], ".".join(name.split(".")[:-1]), 0, -1), depth + 1) if depth < 3 else []
            rts = {(c.file, self.returns.get(c.id, "")) for c in made}
            if len(rts) != 1:
                return []
            rf, rt = next(iter(rts))
            typ = self._named(_dirname(rf), rf, rt) if rt else None
            return self._exported(fn, typ) if typ else []
        scope = fn
        while scope is not None and scope.extra is None:
            scope = scope.lex
        vars_ = scope.extra if scope is not None else {}
        if not qual:
            if name in vars_:
                return []
            cands = self.funcs[d].get(name, [])
            if len(cands) > 1 and not fn.test:
                cands = [c for c in cands if not c.test] or cands
            return cands[:2]
        if qual == "?":
            return self._fuzzy(fn, name, nargs) if kind == "c" else []
        if qual.startswith("lit:"):
            typ = self._named(d, rel, qual[4:])
            return self._on_type(fn, typ, name, nargs, kind) if typ else []
        if qual.startswith("call:"):
            inner = qual[5:]
            targets = self.resolve(fn, ("c", inner.split(".")[-1], ".".join(inner.split(".")[:-1]), 0, -1), depth + 1) if depth < 3 else []
            rts = {(c.file, self.returns.get(c.id, "")) for c in targets}
            if len(rts) == 1:
                rf, rt = next(iter(rts))
                typ = self._named(_dirname(rf), rf, rt) if rt else None
                if typ:
                    return self._on_type(fn, typ, name, nargs, kind)
                if typ is False:
                    return []
            return self._fuzzy(fn, name, nargs) if kind == "c" else []
        head = qual.split(".")[0]
        if "." not in qual and qual not in vars_:
            target = self.imports.get(rel, {}).get(qual)
            if target is not None:
                cands = self.funcs[target].get(name, [])
                return [c for c in cands if not c.test][:2] or cands[:1]
            if qual in self.ext_alias.get(rel, ()):
                return []
            # a type name: `Store.Method` (method expression) or package-level variable
            if (d, qual) in self.structs:
                return self._methods_of((d, qual), name)
        if head in self.ext_alias.get(rel, ()) and head not in vars_ and head not in self.imports.get(rel, {}):
            return []
        typ = self._type_of(fn, qual, depth)
        if typ is False:
            return []
        if typ:
            return self._on_type(fn, typ, name, nargs, kind)
        if kind == "r":
            cands = [c for ms in (self.methods.get(k, {}).get(name, []) for k in self.dir_types.get(d, ())) for c in ms
                     if fn.test or not c.test]
            return cands if len(cands) == 1 and name not in self.ix.ambiguous else []
        return self._fuzzy(fn, name, nargs)

    def _on_type(self, fn: Fn, typ: tuple[str, str], name: str, nargs: int, kind: str) -> list[Fn]:
        hit = self._methods_of(typ, name)
        if hit:
            return hit
        if typ in self.structs:
            # a method promoted from an embedded interface (`type querier struct{ database.Store }`) is a call
            # through that interface; anything else is a field holding a func or a method of an external type
            for emb in self._embeds_of(typ):
                if emb in self.ifaces and emb not in self.structs and name in self._iface_methods(emb):
                    return self._dispatch(fn, emb, name, nargs)
            return []
        if typ in self.ifaces:
            return self._dispatch(fn, typ, name, nargs)
        return self._fuzzy(fn, name, nargs) if kind == "c" else []

    # -- interfaces -----------------------------------------------------------
    def _embed_key(self, d: str, text: str) -> tuple[str, str] | None:
        """(package dir, type) of an embedded type written in package `d`; None for a type outside the repo."""
        if "." not in text:
            return (d, text)
        alias, _, tname = text.partition(".")
        target = self.dir_alias.get((d, alias))
        return (target, tname) if target is not None else None

    def _embeds_of(self, typ: tuple[str, str]) -> list[tuple[str, str]]:
        return [k for k in (self._embed_key(typ[0], e) for e in self.embeds.get(typ, ())) if k is not None]

    def _iface_methods(self, typ: tuple[str, str], depth: int = 0) -> frozenset[str]:
        """Method names of an interface, with those of the interfaces it embeds (the ones declared in the repo)."""
        got = self._iface_sets.get(typ)
        if got is not None:
            return got
        names = set(self.ifaces.get(typ, ()))
        if depth < 5:
            for emb in self.iface_embeds.get(typ, ()):
                key = self._embed_key(typ[0], emb)
                if key is not None and key != typ and key in self.ifaces:
                    names |= self._iface_methods(key, depth + 1)
        got = frozenset(names)
        if depth == 0:
            self._iface_sets[typ] = got
        return got

    def _method_names(self, typ: tuple[str, str], depth: int = 0) -> frozenset[str]:
        """Every method name a struct type answers to: its own and those promoted from the types it embeds."""
        got = self._name_sets.get(typ)
        if got is not None:
            return got
        names = set(self.methods.get(typ, ()))
        if depth < 4:
            for key in self._embeds_of(typ):
                if key == typ:
                    continue
                if key in self.ifaces and key not in self.structs:
                    names |= self._iface_methods(key)
                else:
                    names |= self._method_names(key, depth + 1)
        got = frozenset(names)
        if depth == 0:
            self._name_sets[typ] = got
        return got

    def _implements(self, typ: tuple[str, str], name: str, wanted: frozenset[str], depth: int = 0) -> bool:
        """True when `typ`, or a struct that embeds it without redefining `name`, has every method in `wanted`."""
        if wanted <= self._method_names(typ):
            return True
        if depth >= 3:
            return False
        if self._embedded_in is None:
            self._embedded_in = defaultdict(list)
            for outer in self.embeds:
                for key in self._embeds_of(outer):
                    self._embedded_in[key].append(outer)
        for outer in self._embedded_in.get(typ, ()):
            if name not in self.methods.get(outer, ()) and self._implements(outer, name, wanted, depth + 1):
                return True
        return False

    @staticmethod
    def _is_mock(c: Fn) -> bool:
        return bool(_GO_MOCK_PATH.search(c.file) or _GO_MOCK_TYPE.search(c.container))

    def _dispatch(self, fn: Fn, typ: tuple[str, str], name: str, nargs: int) -> list[Fn]:
        """A call through an interface: the method of every type that implements it.

        A type implements the interface when its method set (own methods, and those promoted from embedded
        types) covers the interface's; a struct that embeds the method's type counts for it. When no type is
        seen to cover it (part of the method set comes from a library type), the call is followed only if one
        single type outside tests and mocks has a method of that name and arity. Tests and mocks are left out
        unless the caller is a test."""
        wanted = self._iface_methods(typ)
        if name not in wanted:
            return []
        key = (typ, name, nargs, fn.test)
        out = self._dispatch_memo.get(key)
        if out is None:
            sig = self._iface_sig(typ, name)
            cands = [c for c in self.by_name.get(name, ())
                     if c.method and (fn.test or not (c.test or self._is_mock(c))) and (nargs < 0 or c.nparams < 0 or c.nparams == nargs)
                     # same name and arity is not enough: the parameter and result types must be the interface's
                     and (sig is None or _sig_fits(sig, self.sigs.get(c.id)))]
            out = [c for c in cands if self._implements((_dirname(c.file), c.container), name, wanted)]
            if not out and name not in self.ix.ambiguous and len({(_dirname(c.file), c.container) for c in cands}) == 1:
                out = cands
            if len(out) > self.ix.settings.max_implementations:
                out = []
            self._dispatch_memo[key] = out
        # An implementation in the caller's own package, when there is exactly one, is the one this caller
        # was written against (a package-private interface with its local implementation).
        if len(out) > 1:
            d = _dirname(fn.file)
            local = [c for c in out if _dirname(c.file) == d and c.container != fn.container]   # not the wrapper calling through itself
            if len({c.container for c in local}) == 1 and typ[0] == d:
                self.ix.fanout[(fn.id, name)] = len({(_dirname(c.file), c.container) for c in out})
                return local
        return out

    def _iface_sig(self, typ: tuple[str, str], name: str, depth: int = 0) -> str | None:
        """Signature of an interface method, looked up through the interfaces it embeds."""
        got = self.iface_sigs.get((typ, name))
        if got is not None or depth > 4:
            return got
        for emb in self.iface_embeds.get(typ, ()):
            key = self._embed_key(typ[0], emb)
            if key is not None and key != typ and key in self.ifaces:
                got = self._iface_sig(key, name, depth + 1)
                if got is not None:
                    return got
        return None

    def _exported(self, fn: Fn, typ: tuple[str, str]) -> list[Fn]:
        """Exported methods of a registered value: of the struct and the structs it embeds, or, for an
        interface, of the types that implement it (at most three, else none)."""
        if typ in self.ifaces and typ not in self.structs and typ not in self.methods:
            wanted = self._iface_methods(typ)
            if not wanted:
                return []
            types: list[tuple[str, str]] = []
            for c in self.by_name.get(min(wanted), ()):
                t = (_dirname(c.file), c.container)
                if c.method and not c.test and not self._is_mock(c) and t not in types and wanted <= self._method_names(t):
                    types.append(t)
            if not 1 <= len(types) <= 3:
                return []
            return [f for t in types for f in self._exported_of(t)]
        return self._exported_of(typ)

    def _exported_of(self, typ: tuple[str, str], depth: int = 0) -> list[Fn]:
        out = [f for ms in self.methods.get(typ, {}).values() for f in ms if f.name[:1].isupper() and not f.test]
        if depth < 3:
            have = {f.name for f in out}
            for key in self._embeds_of(typ):        # promoted methods, unless the outer type redefines them
                if key != typ and key in self.methods:
                    for f in self._exported_of(key, depth + 1):
                        if f.name not in have:
                            have.add(f.name)
                            out.append(f)
        return out

    def _fuzzy(self, fn: Fn, name: str, nargs: int) -> list[Fn]:
        imported = self._imported_dirs.get(fn.file)
        if imported is None:
            imported = self._imported_dirs[fn.file] = set(self.imports.get(fn.file, {}).values()) | {_dirname(fn.file)}
        return self.by_unique_name(fn, name, nargs, methods=True, same_file_max=2,
                                   scope=lambda c: _dirname(c.file) in imported, repo_wide=False)


# --------------------------------------------------------------------------- Java

def _java_type(text: str) -> str:
    text = text.strip()
    i = text.find("<")
    if i > 0:
        text = text[:i]
    return text.replace("[]", "").split(".")[-1].strip()


class Java(Lang):
    name = "java"
    CLASS_TYPES = ("class_declaration", "interface_declaration", "enum_declaration", "record_declaration")

    def __init__(self, index, rules):
        super().__init__(index, rules)
        import tree_sitter_java
        self.language = Language(tree_sitter_java.language())
        self.parser = Parser(self.language)
        self.q = Query(self.language, """
            (class_declaration) @class
            (interface_declaration) @class
            (enum_declaration) @class
            (record_declaration) @class
            (method_declaration) @func
            (constructor_declaration) @func
            (method_invocation) @call
            (method_reference) @mref
            (object_creation_expression) @new
            (field_declaration) @field
            (local_variable_declaration) @local
            (formal_parameter) @param
            (resource) @res
        """)
        self.ann_rules = self._compile("annotation")
        self.iface_rules = self._compile("interface")
        self.prefix_anns = set(rules.get("prefix_annotations", []))
        self.classes: dict[str, list[dict]] = defaultdict(list)    # simple name -> class infos
        self.subs: dict[str, set[str]] = defaultdict(set)          # type -> direct subtypes
        self.class_methods: dict[tuple[str, str], list[Fn]] = defaultdict(list)   # (class, method) -> fns
        self.abstract: set[int] = set()     # methods declared without a body (interface, abstract class)

    def prescan(self, rel, src):
        pass

    @staticmethod
    def _annotations(node: Node) -> list[tuple[str, Node | None]]:
        out = []
        for c in node.children:
            if c.type == "modifiers":
                for a in c.named_children:
                    if a.type in ("marker_annotation", "annotation"):
                        out.append((_t(a.child_by_field_name("name")).split(".")[-1], a.child_by_field_name("arguments")))
        return out

    def _ann_value(self, rel: str, args: Node | None, keys: tuple[str, ...]) -> str | None:
        if args is None:
            return None
        for c in args.named_children:
            if c.type == "element_value_pair":
                if _t(c.child_by_field_name("key")) in keys:
                    return self._first_string(rel, c.child_by_field_name("value"))
            else:
                return self._first_string(rel, c)
        return None

    def _first_string(self, rel: str, node: Node | None) -> str | None:
        if node is None:
            return None
        if node.type == "element_value_array_initializer":
            node = node.named_children[0] if node.named_children else None
            if node is None:
                return ""
        return self.ix.consts.eval("java", rel, _t(node))[0]

    def parse(self, rel, src):
        tree = self.parser.parse(src)
        if TREE_HOOK is not None:
            TREE_HOOK(self.name, self.language, rel, src, tree)
        caps = QueryCursor(self.q).captures(tree.root_node)
        is_test = is_test_path(rel) or bool(re.search(r"(^|/)src/(test|it|integration-?test)/|(Test|Tests|IT|TestCase)\.java$", rel))
        infos: dict[int, dict] = {}
        for node in sorted(caps.get("class", []), key=lambda n: n.start_byte):
            name = _t(node.child_by_field_name("name"))
            supers = []
            for key in ("superclass", "interfaces"):
                s = node.child_by_field_name(key)
                if s is not None:
                    supers += [_java_type(x) for x in re.split(r",(?![^<]*>)", re.sub(r"^\s*(extends|implements)\s+", "", _t(s)))]
            for c in node.children:
                if c.type == "extends_interfaces":
                    supers += [_java_type(x) for x in re.split(r",(?![^<]*>)", re.sub(r"^\s*extends\s+", "", _t(c)))]
            anns = self._annotations(node)
            prefix = ""
            for an, args in anns:
                if an in self.prefix_anns:
                    prefix = self._ann_value(rel, args, ("value", "path")) or ""
            outer, p = None, node.parent
            while p is not None and outer is None:
                if p.type in self.CLASS_TYPES:
                    outer = infos.get(p.id)
                p = p.parent
            info = {"name": name, "file": rel, "supers": [s for s in supers if s], "fields": {}, "prefix": prefix,
                    "anns": [a for a, _ in anns], "outer": outer}
            infos[node.id] = info
            self.classes[name].append(info)
            for s in info["supers"]:
                self.subs[s].add(name)

        def owner_class(node: Node) -> dict | None:
            p = node.parent
            while p is not None:
                if p.type in self.CLASS_TYPES:
                    return infos.get(p.id)
                p = p.parent
            return None

        for node in caps.get("field", []):
            info = owner_class(node)
            typ = node.child_by_field_name("type")
            if info is None or typ is None:
                continue
            for c in node.named_children:
                if c.type == "variable_declarator":
                    info["fields"][_t(c.child_by_field_name("name"))] = _java_type(_t(typ))
        for node in sorted(caps.get("func", []), key=lambda n: n.start_byte):
            if node.child_by_field_name("body") is None:
                # declared, not defined: `@Query("select ...") List<X> find(...)` in a repository or DAO interface.
                # It is a function so that the query on it has callers; it never defines an entry point, and it
                # is found by name alone only when it carries an annotation (its implementation is generated).
                info = owner_class(node)
                if info is None:
                    continue
                name = _t(node.child_by_field_name("name"))
                params = node.child_by_field_name("parameters")
                nparams = params.named_child_count if params is not None else 0
                if params is not None and any(c.type == "spread_parameter" for c in params.named_children):
                    nparams = -1
                fn = Fn(rel, "java", name, f"{info['name']}.{name}", info["name"], node, method=True, nparams=nparams, test=is_test)
                self.ix.add_fn(fn)
                fn.extra = {"vars": {}, "class": info}
                self.abstract.add(fn.id)
                self.class_methods[(info["name"], name)].append(fn)
                if any(a != "Override" for a, _ in self._annotations(node)):
                    self.by_name[name].append(fn)
                continue
            info = owner_class(node)
            name = _t(node.child_by_field_name("name"))
            cname = info["name"] if info else ""
            params = node.child_by_field_name("parameters")
            nparams = params.named_child_count if params is not None else 0
            if params is not None and any(c.type == "spread_parameter" for c in params.named_children):
                nparams = -1
            names, p = [name], node.parent
            while p is not None:
                if p.type in self.CLASS_TYPES or p.type in ("method_declaration", "constructor_declaration"):
                    names.append(_t(p.child_by_field_name("name")))
                p = p.parent
            fn = self.add_fn(Fn(rel, "java", name, ".".join(reversed(names)), cname, node, method=True, nparams=nparams,
                                test=is_test))
            fn.extra = {"vars": {}, "class": info}
            self.class_methods[(cname, name)].append(fn)
            line = node.start_point[0] + 1
            anns = self._annotations(node)
            ann_names = {a for a, _ in anns}
            matched = False
            for an, args in anns:
                for rx, rule in self.ann_rules:
                    m = rx.search(an)
                    if not m:
                        continue
                    kind = rule["kind"]
                    if kind == "http":
                        path = self._ann_value(rel, args, ("value", "path"))
                        if rule.get("path_annotation"):
                            path = next((self._ann_value(rel, a2, ("value",)) for n2, a2 in anns if n2 == rule["path_annotation"]), "")
                        spec = rule.get("method", "")
                        method = m.group(1).upper() if spec == "$1" else ""
                        if spec.startswith("kw:") and args is not None:
                            for c in args.named_children:
                                if c.type == "element_value_pair" and _t(c.child_by_field_name("key")) == spec[3:]:
                                    method = "|".join(dict.fromkeys(_VERB_WORD.findall(_t(c.child_by_field_name("value")))))
                        full = _join_path(info["prefix"] if info else "", path or "") or "/"
                        if not full.startswith(("/", "…")):
                            full = "/" + full
                        self.ix.entries.append(Entry("http", _http_name(method, full), rel, line, targets=[fn], path=full, method=method))
                    elif kind == "test":
                        fn.test = True
                        self.ix.entries.append(Entry("test", f"{rel}::{fn.symbol}", rel, line, targets=[fn]))
                    else:
                        label = None
                        if rule.get("name_kwargs"):
                            label = self._ann_value(rel, args, tuple(rule["name_kwargs"]))
                        if kind == "main":
                            ename = f"startup: {fn.symbol}"
                        else:
                            ename = f"{fn.symbol} ({label})" if label else fn.symbol
                        self.ix.entries.append(Entry(kind, ename, rel, line, targets=[fn]))
                    matched = True
                    break
                if matched:
                    break
            if not matched and info is not None:
                for rx, rule in self.iface_rules:
                    vm = re.search(rule["via"], name) if any(rx.search(s) for s in info["supers"]) else None
                    if vm is None or (rule.get("override") and "Override" not in ann_names):
                        continue
                    if node.type != "method_declaration":
                        continue
                    kind = rule["kind"]
                    if kind == "http":      # `doGet` of a servlet, an RPC method of a gRPC service base
                        spec = rule.get("method", "")
                        method = (vm.group(1).upper() if vm.lastindex else "") if spec == "$1" else spec
                        ename = f"{method or 'ANY'} {cname}.{name}" if not rule.get("service") else \
                            f"{method or 'ANY'} {next((s for s in info['supers'] if rx.search(s)), cname).removesuffix(rule['service'])}/{name}"
                    else:
                        ename = f"startup: {fn.symbol}" if kind == "main" else fn.symbol
                    self.ix.entries.append(Entry(kind, ename, rel, line, targets=[fn]))
                    matched = True
                    break
            if not matched and name == "main" and nparams == 1 and b"static" in src[node.start_byte:node.start_byte + 200] \
                    and "String" in _t(params):
                self.ix.entries.append(Entry("test" if is_test else "main", f"main {cname}", rel, line, targets=[fn]))
        self.link(rel, src)
        at = self.ix.at_byte
        for cap in ("param", "local"):
            for node in caps.get(cap, []):
                owner = at(rel, node.start_byte)
                typ = node.child_by_field_name("type")
                if owner is None or typ is None or owner.extra is None:
                    continue
                t = _java_type(_t(typ))
                if cap == "param":
                    owner.extra["vars"][_t(node.child_by_field_name("name"))] = t
                else:
                    for c in node.named_children:
                        if c.type == "variable_declarator":
                            owner.extra["vars"][_t(c.child_by_field_name("name"))] = \
                                self._made_type(c.child_by_field_name("value")) or t if t == "var" else t
        for node in caps.get("res", []):        # try (var qm = new QueryManager()) { ... }
            owner = at(rel, node.start_byte)
            typ, nm = node.child_by_field_name("type"), node.child_by_field_name("name")
            if owner is None or typ is None or nm is None or owner.extra is None:
                continue
            t = _java_type(_t(typ))
            owner.extra["vars"][_t(nm)] = self._made_type(node.child_by_field_name("value")) or t if t == "var" else t
        for node in caps.get("call", []):
            owner = at(rel, node.start_byte)
            if owner is None:
                continue
            obj = node.child_by_field_name("object")
            name = _t(node.child_by_field_name("name"))
            if obj is None:
                qual = ""
            elif obj.type in ("identifier", "this", "super"):
                qual = _t(obj)
            elif obj.type == "field_access" and _t(obj.child_by_field_name("object")) == "this":
                qual = _t(obj.child_by_field_name("field"))
            else:
                made = self._made_type(obj)     # `handle.attach(FooDao.class).find()`, `new Foo().run()`
                qual = "#" + made if made else "?"
            args = node.child_by_field_name("arguments")
            owner.calls.append(("c", name, qual, node.start_point[0] + 1, args.named_child_count if args is not None else -1))
        for node in caps.get("mref", []):
            owner = at(rel, node.start_byte)
            kids = node.named_children
            if owner is None or len(kids) < 2 or kids[-1].type != "identifier":
                continue
            obj = kids[0]
            qual = _t(obj) if obj.type in ("identifier", "this", "super") else "?"
            owner.calls.append(("c", _t(kids[-1]), qual, node.start_point[0] + 1, -1))
        for node in caps.get("new", []):
            owner = at(rel, node.start_byte)
            typ = node.child_by_field_name("type")
            if owner is None or typ is None:
                continue
            args = node.child_by_field_name("arguments")
            owner.calls.append(("n", _java_type(_t(typ)), "", node.start_point[0] + 1, args.named_child_count if args is not None else -1))

    @staticmethod
    def _made_type(value: Node | None) -> str:
        """Type of `new Foo(...)`, or of a call whose only argument is `Foo.class` (`handle.attach(FooDao.class)`,
        `ctx.getBean(Foo.class)`): what such a generic factory returns. "" when it cannot be told."""
        if value is None:
            return ""
        if value.type == "object_creation_expression":
            return _java_type(_t(value.child_by_field_name("type")))
        if value.type == "method_invocation":
            args = value.child_by_field_name("arguments")
            if args is not None and args.named_child_count == 1 and args.named_children[0].type == "class_literal":
                lit = args.named_children[0]
                return _java_type(_t(lit.named_children[0])) if lit.named_children else ""
        return ""

    # -- resolution -----------------------------------------------------------
    def _family(self, cls: str, *, up: bool = True, down: bool = True) -> list[str]:
        """The class, its ancestors and its descendants. Never siblings: an inherited call cannot land in a sister class."""
        order, seen = [cls], {cls}
        for go_up in ([True] if up else []) + ([False] if down else []):
            todo = deque([(cls, 0)])
            while todo:
                c, depth = todo.popleft()
                if depth >= 6:
                    continue
                if go_up:
                    nxt = [s for info in self.classes.get(c, ()) for s in info["supers"]]
                else:
                    nxt = sorted(self.subs.get(c, ()))
                for n in nxt:
                    if n not in seen and n in self.classes:
                        seen.add(n)
                        order.append(n)
                        todo.append((n, depth + 1))
        return order

    def _in_class(self, cls: str, name: str, nargs: int, *, up: bool = True, down: bool = True) -> list[Fn]:
        out = []
        for c in self._family(cls, up=up, down=down):
            for f in self.class_methods.get((c, name), ()):
                if nargs < 0 or f.nparams < 0 or f.nparams == nargs:
                    out.append(f)
        # the limit counts definitions: a declaration without a body is no alternative
        return out if sum(1 for f in out if f.id not in self.abstract) <= self.ix.settings.max_overrides else []

    def _field_type(self, info: dict | None, var: str) -> str | None:
        seen = 0
        todo = [info] if info else []
        while todo and seen < 12:
            cur = todo.pop(0)
            seen += 1
            t = cur["fields"].get(var)
            if t is not None:
                return t
            for s in cur["supers"]:
                todo += self.classes.get(s, [])
            if cur["outer"] is not None:        # an inner class reads the fields of the class around it
                todo.append(cur["outer"])
        return None

    def resolve(self, fn, call):
        kind, name, qual, _line, nargs = call
        info = fn.extra["class"] if fn.extra else None
        cname = fn.container
        if kind == "n":
            if name not in self.classes:
                return []
            return [f for f in self.class_methods.get((name, name), ()) if f.nparams < 0 or nargs < 0 or f.nparams == nargs]
        if qual in ("", "this"):
            hit = self._in_class(cname, name, nargs)
            if hit or not info:
                return hit
            outer = info["outer"]       # an inner class calling a method of the class around it
            while outer is not None:
                hit = self._in_class(outer["name"], name, nargs)
                if hit:
                    return hit
                outer = outer["outer"]
            return []
        if qual == "super":
            return self._in_class(cname, name, nargs, down=False)[1:] or self._in_class(cname, name, nargs, down=False)
        if qual == "?":
            if name in self.ix.ambiguous or re.match(r"^(get|set|is)[A-Z]", name):
                return []
            return self.by_unique_name(fn, name, nargs, methods=True, same_file_max=1)
        if qual.startswith("#"):
            return self._in_class(qual[1:], name, nargs) if qual[1:] in self.classes else []
        t = fn.extra["vars"].get(qual) if fn.extra else None
        if t is None:
            t = self._field_type(info, qual)
        if t is None and qual[:1].isupper():
            t = qual                # a static call on a class
        if t is None or t == "var":
            if name in self.ix.ambiguous or re.match(r"^(get|set|is)[A-Z]", name):
                return []
            return self.by_unique_name(fn, name, nargs, methods=True, same_file_max=1)
        if t not in self.classes:
            # a library type; when classes of this repository implement it (an interface from an API jar), the
            # call lands in those implementations
            return self._in_class(t, name, nargs, up=False) if t in self.subs else []
        return self._in_class(t, name, nargs)


LANGS = {"python": Python, "rust": Rust, "go": Go, "java": Java}


# --------------------------------------------------------------------------- roles by path

class PathRoles:
    def __init__(self, rules: dict):
        self.roles = []
        for role, spec in rules.get("roles", {}).items():
            self.roles.append((role, set(spec.get("dirs", [])), set(spec.get("tokens", [])),
                               [re.compile(p) for p in spec.get("files", [])]))
        self._cache: dict[str, str] = {}
        self.skip: set[str] = set()         # directory names that say nothing here (see `mcp_tools`)

    def mcp_tools(self) -> None:
        """The repository registers MCP tools: its `tools/` directory holds their handlers, not tooling."""
        self.skip = {"tools", "tool"}
        self._cache.clear()

    def of_dir(self, d: str) -> str:
        got = self._cache.get(d)
        if got is None:
            got = ""
            for seg in reversed([s for s in d.split("/") if s]):
                low = seg.lower()
                if low in self.skip:
                    continue
                words = set(re.split(r"[-_. ]+", low))
                for role, dirs, tokens, _ in self.roles:
                    if low in dirs or words & tokens:
                        got = role
                        break
                if got:
                    break
            self._cache[d] = got
        return got

    def of(self, rel: str) -> str:
        base = os.path.basename(rel)
        for role, _, _, files in self.roles:
            if any(p.search(base) for p in files):
                return role
        return self.of_dir(os.path.dirname(rel))


# --------------------------------------------------------------------------- areas

def build_areas(sites: list[dict], roles: PathRoles) -> list[dict]:
    """Directory groups that hold call sites: top level, split deeper where one directory holds most of them."""
    total = len(sites)
    if not total:
        return []

    def children(path: str, rows: list[dict]) -> dict[str, list[dict]]:
        """Rows by the next directory below `path`; files directly in `path` stay under `path`."""
        depth = 0 if path == "" else path.count("/") + 1
        parts: dict[str, list[dict]] = defaultdict(list)
        for s in rows:
            segs = os.path.dirname(s["file"]).split("/") if os.path.dirname(s["file"]) else []
            parts["/".join(segs[: depth + 1]) if len(segs) > depth else path].append(s)
        return parts

    def collapse(path: str, rows: list[dict]) -> str:
        """Follow a chain of single directories (`src/main/java/com/acme`) down to where it branches."""
        while True:
            parts = children(path, rows)
            if len(parts) != 1 or path in parts:
                return path
            path = next(iter(parts))

    groups: dict[str, list[dict]] = {}
    splits: dict[str, int] = {}
    for child, rows in children("", sites).items():
        key = collapse(child, rows) if child else "."
        groups[key], splits[key] = rows, 0
    final: set[str] = set()
    while len(groups) < 60:
        big = [g for g, rows in groups.items() if g != "." and g not in final and splits[g] < 3
               and len(rows) > max(0.12 * total, 40)]
        if not big:
            break
        g = max(big, key=lambda k: len(groups[k]))
        parts = children(g, groups[g])
        if len(parts) < 2 or len(groups) + len(parts) - 1 > 60:
            final.add(g)
            continue
        n = splits.pop(g)
        del groups[g]
        for child, rows in parts.items():
            if child == g:              # files directly in the directory that was split
                groups[g], splits[g] = rows, n
                final.add(g)
            else:
                key = collapse(child, rows)
                groups[key], splits[key] = rows, n + 1
    areas = []
    for path, rows in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        live = [r for r in rows if not r["is_test"]] or rows       # tests beside the code do not make the area a test area
        counts = Counter(r["role"] for r in live)
        by_path = roles.of_dir(path) if path != "." else ""
        top_role, top_n = counts.most_common(1)[0]
        if top_n * 2 > len(live):
            role = top_role
            basis = "entry_point" if any(r["role_basis"] == "entry_point" for r in live if r["role"] == top_role) else "path"
        else:
            role, basis = by_path or "unknown", "path"
        files = Counter(r["file"] for r in live)
        areas.append({"path": path, "role": role, "description": "", "basis": basis, "sites": len(rows),
                      "sample_files": [f for f, _ in files.most_common(5)]})
    return areas


# --------------------------------------------------------------------------- driver

CONST_DECL = {
    "python": re.compile(r"^\s*([A-Za-z_]\w*)\s*(?::[^=]+)?=(?!=)"),
    "rust": re.compile(r"\b(?:const|static)\s+(?:mut\s+)?([A-Za-z_]\w*)\s*:"),
    "go": re.compile(r"^\s*(?:const\s+|var\s+)?([A-Za-z_]\w*)(?:\s+[\w.\[\]*]+)?\s*:?=(?!=)"),
    "java": re.compile(r"\b(?:String|StringBuilder|var)\s+([A-Za-z_]\w*)\s*="),
}


def _const_names(root: Path, sites: list[dict]) -> dict[tuple[str, str], list[dict]]:
    """Names of the constants that hold SQL outside any function, so their uses can be found."""
    wanted: dict[tuple[str, str], list[dict]] = defaultdict(list)
    by_file: dict[str, list[dict]] = defaultdict(list)
    for s in sites:
        if s["kind"] == "sql_string" and s["language"] in CONST_DECL:
            by_file[s["file"]].append(s)
    for rel, rows in by_file.items():
        try:
            lines = (root / rel).read_text(encoding="utf-8", errors="replace").split("\n")
        except OSError:
            continue
        for s in rows:
            rx = CONST_DECL[s["language"]]
            for ln in range(s["line"], max(0, s["line"] - 3), -1):
                if ln - 1 >= len(lines):
                    continue
                m = rx.search(lines[ln - 1])
                if m:
                    if len(m.group(1)) >= 4:
                        s["_const"] = m.group(1)
                        wanted[(s["language"], m.group(1))].append(s)
                    break
    return wanted


_ASCII_WORD = re.compile(rb"[A-Za-z0-9_]+")
_WORDS = re.compile(rb"\w{4,}")         # a constant's name has four letters or more (`_const_names`)


# Called with (language name, grammar, file, source, tree) for every file the call graph parses, while it has the
# tree: the loop scan reads its part there instead of parsing the file again. Set by `annotate` for one run.
TREE_HOOK = None


def _read_source(root: Path, rel: str) -> bytes | None:
    try:
        p = root / rel
        if READ.too_large(p, p.stat().st_size):     # the run's file-size setting; the skip is recorded there
            return None
        return p.read_bytes()
    except OSError:
        return None


def _compact_calls(fns) -> None:
    """Keep one call per (kind, name, qualifier, arity) in each function and share the name strings.
    Linking resolves a function's calls by that key, so repeats only cost memory until then."""
    if KEEP_CALLS:
        return
    intern = sys.intern
    for f in fns:
        calls = f.calls
        if not calls:
            continue
        seen: dict[tuple, tuple] = {}
        for c in calls:
            key = (c[0], c[1], c[2], c[4])
            if key not in seen:
                seen[key] = (c[0], intern(c[1]), intern(c[2]), c[3], c[4])
        f.calls = list(seen.values())


def build(root: Path, by_lang: dict[str, list[str]], rules: dict, wanted: dict | None = None, progress=None,
          settings: "Settings | dict | None" = None):
    """Parse every file and link the call graph. Returns (index, languages, entry points, callers by function id)."""
    ix = Index(root, rules, Settings.of(settings))
    for files in by_lang.values():
        ix.files_seen.update(files)
    wanted = wanted or {}
    langs: dict[str, Lang] = {}
    for lang, files in sorted(by_lang.items()):
        cls = LANGS.get(lang)
        if cls is None:
            continue
        try:
            handler = cls(ix, rules.get(lang, {}))
        except Exception:       # a grammar that is not installed must not stop discovery
            ix.errors += 1
            continue
        langs[lang] = handler
        if progress:
            progress(f"origins: {lang} call graph")
        names = sorted({n for (lg, n) in wanted if lg == lang})
        # Uses of the SQL constants. One alternation of every name is slow on a big repository (each position
        # tries each name), so a file is first cut into words: only the names it really holds are searched.
        # A name that is not a plain ASCII word keeps the single alternation, whose matches may overlap others.
        plain = {n.encode() for n in names}
        if any(len(n) < 4 or not _ASCII_WORD.fullmatch(n) for n in plain):
            plain = set()
        const_re = re.compile(rb"\b(" + b"|".join(re.escape(n.encode()) for n in names) + rb")\b") if names and not plain else None
        sources: dict[str, bytes] = {}
        for rel in files:
            src = _read_source(root, rel)
            if src is None:
                continue
            sources[rel] = src
            try:
                handler.prescan(rel, src)
                ix.consts.scan(lang, rel, src)
            except Exception:
                if DEBUG:
                    raise
                ix.errors += 1
        for rel in list(sources):
            src = sources.pop(rel)      # a parsed file's text is let go: the graph grows as the sources shrink
            try:
                handler.parse(rel, src)
            except Exception:
                if DEBUG:
                    raise
                ix.errors += 1
                continue
            finally:
                _compact_calls(ix.by_file.get(rel, ()))
            if plain:
                for raw in plain.intersection(_WORDS.findall(src)):
                    name = raw.decode()
                    for pos in _whole_words(src, raw):
                        owner = ix.at_byte(rel, pos)
                        if owner is not None and not owner.module:
                            ix.const_uses[(lang, name)].add(owner.id)
            elif const_re is not None:
                for m in const_re.finditer(src):
                    owner = ix.at_byte(rel, m.start())
                    if owner is not None and not owner.module:
                        ix.const_uses[(lang, m.group(1).decode())].add(owner.id)
        try:
            handler.finish()
        except Exception:
            if DEBUG:
                raise
            ix.errors += 1

    if progress:
        progress(f"origins: linking {len(ix.fns)} functions, {len(ix.entries)} entry points")
    entries = _resolve_entries(ix, langs)
    callers = _build_graph(ix, langs, entries)
    return ix, langs, entries, callers


def annotate(root: Path, by_lang: dict[str, list[str]], sites: list[dict], progress=None, *,
             settings: "Settings | dict | None" = None, extra: list[dict] | None = None) -> dict:
    """Add role, role_basis, origins and origin_count to every site. Returns entry_points, areas and counts.
    `settings`: a `Settings`, or a mapping of some of its fields (the `[discover.origins]` table); None = `SETTINGS`.
    `extra`: call sites of another kind of finding (kinds/pipeline.trace_proxies): traced the same way (origins, role,
    loops), never counted in the summary, the areas or an entry point's sites."""
    extra = list(extra or [])
    started = time.monotonic()
    cfg = Settings.of(settings)
    rules = load_entry_rules()
    roles = PathRoles(rules)
    wanted = _const_names(root, sites)
    from . import loops     # loop_context: the loops a site's callers run it in (discover/loops.py)
    loop_settings = {**vars(cfg), **(settings if isinstance(settings, dict) else {})}
    global TREE_HOOK
    prescan = loops.Prescan() if loops.Settings.of(loop_settings).loops else None
    TREE_HOOK = prescan.add if prescan is not None else None
    try:
        ix, langs, entries, callers = build(root, by_lang, rules, wanted, progress, cfg)
    finally:
        TREE_HOOK = None
    if KEEP_GRAPH:
        global GRAPH
        GRAPH = {"ix": ix, "langs": langs, "entries": entries, "callers": callers, "max_depth": cfg.max_depth,
                 "max_nodes": cfg.max_nodes}
    lp = loops.Tracker(root, ix, langs, callers, entries, sites, loop_settings, prescan)
    by_target: dict[int, list[int]] = defaultdict(list)
    by_view: dict[tuple[str, str], list[int]] = defaultdict(list)       # Python view class -> its entry points
    for i, e in enumerate(entries):
        for t in e.targets:
            by_target[t.id].append(i)
        if e.view is not None and e.kind not in TEST_KINDS:
            by_view[e.view].append(i)

    cache: dict[int, dict[int, int]] = {}
    guessed = ix.guessed
    # entry -> (hops, implementations at the first guessed hop, the method there, guessed hops on the path,
    # the path) for the origins of the function last asked about that are only reached through a guessed hop
    via_cache: dict[int, dict[int, tuple]] = {}
    path_cache: dict[int, dict[int, list[int]]] = {}

    def reach(fid: int) -> dict[int, int]:
        """Entry points that reach a function, with hops. A walk state is (function, came through a guessed
        hop): an entry point found without one is certain, and a certain path is preferred to a shorter guess."""
        got = cache.get(fid)
        if got is not None:
            return got
        start = (fid, 0)
        seen: dict[tuple[int, int], int] = {start: 0}
        parent: dict[tuple[int, int], tuple] = {}
        todo = deque([start])
        found: dict[int, int] = {}
        states: dict[int, tuple[int, int]] = {}
        while todo:
            state = todo.popleft()
            f, g = state
            depth = seen[state]
            for e in by_target.get(f, ()):
                if e not in found or (not g and states[e][1]):
                    found[e], states[e] = depth, state
            if depth >= cfg.max_depth or len(seen) >= cfg.max_nodes:
                continue
            for c in callers.get(f, ()):
                n = guessed.get((f, c), 0)
                nxt = (c, 1 if (g or n) else 0)
                if nxt in seen or (nxt[1] and (c, 0) in seen):
                    continue
                seen[nxt] = depth + 1
                parent[nxt] = (state, n, f)
                todo.append(nxt)
        via: dict[int, tuple] = {}
        paths: dict[int, list[int]] = {}
        keep = lp.keep(found, states)
        for e, state in states.items():
            if not state[1] and not RECORD_PATHS and e not in keep and entries[e].kind != "job":
                continue
            edges, cur = [], state           # (callee, caller, implementations), walked from the entry point down
            while cur in parent:
                prev, n, callee = parent[cur]
                edges.append((callee, cur[0], n))
                cur = prev
            edges.reverse()                  # now from the site up
            paths[e] = [fid] + [caller for _, caller, _ in edges]
            guesses = [(n, callee, hop) for hop, (callee, _, n) in enumerate(edges, 1) if n]
            if state[1] and guesses:
                via[e] = (guesses[0][0], guesses[0][1], guesses[0][2], len(guesses))
        lp.walked(fid, seen, parent)
        cache[fid], via_cache[fid], path_cache[fid] = found, via, paths
        return found

    entry_sites = Counter()
    entry_effects = Counter()       # call sites of other kinds (a call out, a publish) an entry point reaches
    extra_ids = {id(s) for s in extra}
    for s in sites + extra:
        s["role"], s["role_basis"], s["origins"], s["origin_count"] = "unknown", "path", [], 0
        fn = ix.at_line(s["file"], s["line"]) if s["language"] in langs else None
        found: dict[int, int] = {}
        const = s.pop("_const", None)
        in_test_fn = False
        via: dict[int, tuple] = {}
        paths: dict[int, list[int]] = {}
        if fn is not None and not fn.module:
            found = reach(fn.id)
            via, paths = via_cache[fn.id], path_cache[fn.id]
            in_test_fn = fn.test
        else:
            users = _const_users(ix, s, const, wanted) if const else []
            if users:
                for u in users:
                    for e, hops in reach(u).items():
                        sure, was_sure = e not in via_cache[u], e in found and e not in via
                        if e not in found or (sure and not was_sure) or (sure == was_sure and hops < found[e]):
                            found[e] = hops
                            via.pop(e, None)
                            if not sure:
                                via[e] = via_cache[u][e]
                            if e in path_cache[u]:
                                paths[e] = path_cache[u][e]
            elif fn is not None:        # module-level Python code
                found = reach(fn.id)
                via, paths = via_cache[fn.id], path_cache[fn.id]
                py = langs.get("python")
                if not found and s["kind"] == "call" and s["language"] == "python" and isinstance(py, Python) \
                        and s["file"] not in py.imported_files and not s["is_test"]:
                    found = {-1: 0}
        if in_test_fn and not s["is_test"]:
            s["is_test"] = True
        if found and _handed_on(s):
            # a template context processor runs what it evaluates; a queryset it hands to the template runs only where
            # the template reads it (and the template may not): not counted as run on every rendered page
            found = {e: h for e, h in found.items() if not (h == 0 and e >= 0 and entries[e].method == "RENDER")}
        if by_view and s["language"] == "python" and (fn is None or fn.module) and not s["is_test"]:
            # a statement written in a class body (`queryset = Site.objects.all()` of a view): the methods the framework
            # calls on that class, or on a class that inherits the attribute, are what runs it. Said as a guess.
            cls = langs["python"].class_at(s["file"], s["line"])
            users = langs["python"].views_using(cls, by_view) if cls is not None else []
            if users:
                found = {e: h for e, h in found.items() if e != -1}
                via = dict(via)
                for e in users:
                    if e not in found:
                        found[e] = 1
                        via[e] = (0, -1, 1, 1)
        ranked = []
        for e, hops in found.items():
            if e == -1:
                ranked.append((False, False, 0, KIND_ORDER["cli"], f"python {s['file']}", "cli", s["file"], 1, -1))
                continue
            ent = entries[e]
            ranked.append((ent.kind in TEST_KINDS, e in via, hops, KIND_ORDER.get(ent.kind, 9), ent.name, ent.kind, ent.file, ent.line, e))
            if id(s) not in extra_ids:
                entry_sites[e] += 1
            elif not s["is_test"]:
                entry_effects[e] += 1
        real = [r for r in ranked if not r[0]]
        shown = sorted(real) if (real and not s["is_test"]) else sorted(ranked)
        if not s["is_test"]:
            s["test_origin_count"] = len(ranked) - len(real)
            counted = real
        else:
            counted = ranked
        s["origins"] = []
        listed = shown[:cfg.max_origins]
        # background work past the listed routes keeps the last place, with its path: a schedule is read from it (heat.py)
        bg = next((r for r in shown if r[5] in ("job", "workflow", "activity", "consumer")), None)
        if bg is not None and listed and bg not in listed and not any(r[5] == bg[5] for r in listed):
            listed = listed[:-1] + [bg]
        for r in listed:
            origin = {"kind": r[5], "name": r[4], "file": r[6], "line": r[7], "hops": r[2]}
            if r[1]:
                # reached only through a call that was followed to several implementations: a static guess
                n, callee, hop, count = via[r[8]]
                origin["verified"] = False
                if callee == -1:
                    # kind "framework": no call in the source; the framework reads the class attribute the statement is in
                    origin["via"] = {"kind": "framework", "method": "class attribute read by the view's methods", "implementations": 1,
                                     "hop": hop, "guessed_hops": count}
                    s["origins"].append(origin)
                    continue
                # kind "interface": the call went through an interface or base class with `implementations`
                # definitions of the method. kind "name": the receiver's type is not known and the method was
                # matched by name (`implementations` = how many were matched).
                origin["via"] = {"kind": "interface" if n > 0 else "name", "method": ix.fns[callee].symbol,
                                 "implementations": abs(n), "hop": hop, "guessed_hops": count}
                path = paths.get(r[8]) or ()
                why = ix.framework_edges.get((callee, path[hop])) if len(path) > hop else None
                if why:         # kind "framework": the framework makes the call (a view's action runs its serializer)
                    origin["via"].update(kind="framework", framework=why)
            # a kind's call site (extra) keeps its path: the heat of a finding (heat.py) reads the functions between
            # the site and the entry point, to find a measured statement in a caller up the chain
            if (RECORD_PATHS or id(s) in extra_ids or (r is bg and r[5] == "job" and r[2] > 0)) and r[8] in paths:
                origin["path"] = [f"{ix.fns[i].file}:{ix.fns[i].start}-{ix.fns[i].end} {ix.fns[i].symbol}" for i in paths[r[8]]]
            lp.attach(s, origin, paths.get(r[8]))
            s["origins"].append(origin)
        if not real and not s["is_test"]:
            s["origins"] = []
        s["origin_count"] = len(counted)
        lp.site(s, fn, [p[0] for p in paths.values()])
        if not s["is_test"]:
            s["origin_count_certain"] = sum(1 for r in real if not r[1])
        s["_kinds"] = {r[5] for r in real}
        s["_starts"] = {r[6] for r in real if r[5] in ("main", "cli")}

    from . import resultuse     # result_use: what the code does with a read's result, up its callers (discover/resultuse.py)
    try:
        used = resultuse.annotate(root, ix, callers, sites, loop_settings)
    except Exception:
        if DEBUG:
            raise
        ix.errors += 1
        used = {}
    if any(e.kind == "http" and str(e.name).startswith("MCP ") for e in entries):
        roles.mcp_tools()
    from .commands import published
    starts = {f for s in sites + extra for f in s["_starts"]}
    _assign_roles(sites + extra, roles, published(root, starts))
    for s in sites + extra:
        s.pop("_kinds", None)
        s.pop("_starts", None)

    def at_start(e: Entry) -> bool:
        """A background loop started, through its callers, by a startup hook or a process start."""
        if not isinstance(e.decl, Fn):
            return False
        seen, todo = {e.decl.id}, deque([(e.decl.id, 0)])
        while todo:
            f, d = todo.popleft()
            if any(entries[k].kind in ("main", "cli") for k in by_target.get(f, ())):
                return True
            if d < cfg.max_depth and len(seen) < cfg.max_nodes:
                for c in callers.get(f, ()):
                    if c not in seen:
                        seen.add(c)
                        todo.append((c, d + 1))
        return False

    entry_points = []
    for i, e in enumerate(entries):
        n = entry_sites.get(i, 0)
        no_store = False
        if not n and (e.kind in TEST_KINDS or e.loop_only or e.tag == "loop"):
            # tests and spawned loops that reach nothing are noise in the listing; a loop that calls out or publishes,
            # or that a startup hook or a process start runs, is a job whose store was not found
            if e.kind in TEST_KINDS or not (entry_effects.get(i) or at_start(e)):
                continue
            no_store = True
        entry_points.append({"kind": e.kind, "name": e.name, "file": e.file, "line": e.line,
                             "symbol": e.targets[0].symbol if e.targets else "", "sites": n,
                             **({"no_store": True} if no_store else {}), **({"imported": True} if e.tag == "imported" else {})})
    entry_points.sort(key=lambda e: (e["file"], e["line"], e["name"], -e["sites"]))
    # one registration read by two rules (a "use server" export that is also a wrapped action) is listed once
    entry_points = [e for i, e in enumerate(entry_points) if not i or
                    any(e[k] != entry_points[i - 1][k] for k in ("kind", "name", "file", "line"))]
    live =[s for s in sites if not s["is_test"]]
    hops = Counter(s["origins"][0]["hops"] for s in live if s["origins"])
    guess_only = sum(1 for s in live if s["origins"] and not s.get("origin_count_certain"))
    return {
        "entry_points": entry_points,
        "areas": build_areas(sites, roles),
        "summary": {
            "seconds": round(time.monotonic() - started, 1),
            "functions": len(ix.fns),
            "entry_points": dict(Counter(e.kind for e in entries).most_common()),
            "sites_with_origin": sum(1 for s in live if s["origins"]),
            # of those, the sites every origin of which goes through a call followed to several implementations
            "sites_with_guessed_origin_only": guess_only,
            "by_role": dict(Counter(s["role"] for s in sites).most_common()),
            "by_role_basis": dict(Counter(s["role_basis"] for s in sites).most_common()),
            "nearest_origin_hops": {str(k): v for k, v in sorted(hops.items())},
            "parse_errors": ix.errors,
            "loops": lp.summary(sites),
            "result_use": used,
        },
    }


def _handed_on(site: dict) -> bool:
    """An ORM read the function hands on unevaluated (returned, or put in a dict or list): it runs where that is read."""
    from . import orm_django as dj, orm_sqlalchemy as sa
    notes = (site.get("orm") or {}).get("notes") or ""
    return any(n in notes for n in (dj.RETURNED, dj.HANDED_ON, sa.RETURNED, sa.HANDED_ON))


def _const_users(ix: Index, site: dict, const: str, wanted: dict) -> list[int]:
    """Functions that read a SQL constant declared outside any function."""
    lang = site["language"]
    users = ix.const_uses.get((lang, const), ())
    if not users:
        return []
    same_file = [u for u in users if ix.fns[u].file == site["file"]]
    if same_file:
        return same_file
    if len({s["file"] for s in wanted.get((lang, const), ())}) != 1 or len(const) < 6:
        return []       # the same constant name is declared in several files: not followed across files
    d = os.path.dirname(site["file"])
    near = [u for u in users if os.path.dirname(ix.fns[u].file) == d]
    return near or list(users)[:50]


def _resolve_entries(ix: Index, langs: dict[str, Lang]) -> list[Entry]:
    """Turn handler references into functions, apply nest prefixes, drop entries that point nowhere."""
    out: list[Entry] = []
    rust = langs.get("rust")
    go = langs.get("go")
    for e in ix.entries:
        lang = None
        if e.each == "verb" and langs.get("python") is not None:
            langs["python"].last_view = None
        for ctx, call in e.pending:
            if ctx is None:
                continue
            lang = langs.get(ctx.lang)
            if lang is None:
                continue
            try:
                found = lang.resolve(ctx, call)
            except Exception:
                if DEBUG:
                    raise
                ix.errors += 1
                found = []
            for t in found:
                if t not in e.targets:
                    e.targets.append(t)
        if not e.targets:
            continue
        if e.each:
            # a class or service registered as a whole: every method of it is an entry point of its own
            names = e.only() if callable(e.only) else None
            py = langs.get("python")
            for t in e.targets:
                if t.test or (isinstance(e.decl, Fn) and e.decl.test) or (names is not None and t.name not in names):
                    continue
                if e.each == "verb" and isinstance(py, Python):      # `GET /path` per verb method, `ANY /path/action` otherwise
                    verb = py.view_verbs.get(t.name) or py.view_actions.get(t.name)
                    path = e.path or "…"
                    ename = _http_name(verb, path) if verb else _http_name("ANY", _join_path(path, t.name))
                else:
                    if names is None and t.lang == "go" and t.nparams not in (1, 2):
                        continue        # not the shape of an RPC method: (ctx, request) or (request, stream) or (stream)
                    ename = f"{e.name}/{t.name}"
                out.append(Entry(e.kind, ename, e.file, e.line, targets=[t], decl=e.decl, path=e.path, method=e.method))
                if e.each == "verb" and isinstance(py, Python):
                    out[-1].view = getattr(py, "last_view", None)
            continue
        if e.loop_only:
            e.targets = [t for t in e.targets if t.loop]
            if not e.targets:
                continue
            e.name = e.targets[0].symbol or e.name
        if not e.name or e.name == "…":
            t = ([t for t in e.targets if not t.inline] or e.targets)[-1]
            e.name = t.symbol or t.name
            if t.lang == "go" and not t.container and isinstance(go, Go):      # `Workflow` exists in many packages
                e.name = f"{go.pkg_name.get(os.path.dirname(t.file), '')}.{t.name}".lstrip(".")
        if e.tag == "routes!":       # utoipa-axum: the handler's own attribute names the route
            if isinstance(rust, Rust) and any(t.id in rust.http_attr for t in e.targets):
                continue
            e.name = f"ANY {e.targets[0].symbol}"
        if e.kind not in TEST_KINDS and (all(t.test for t in e.targets) or (isinstance(e.decl, Fn) and e.decl.test)):
            continue        # a route, worker or job wired up inside test code
        out.append(e)
    # nest("/prefix", child_router()) -> prefix for the routes declared in child_router
    if ix.nests:
        parents: dict[int, list[tuple[int, str | None]]] = defaultdict(list)
        for owner, prefix, call in ix.nests:
            lang = langs.get(owner.lang)
            if lang is None:
                continue
            for t in lang.resolve(owner, call):
                parents[t.id].append((owner.id, prefix))

        def prefix_of(fid: int, depth: int = 0) -> str | None:
            ps = [p for p in parents.get(fid, ()) if not ix.fns[p[0]].test]
            if not ps:
                return ""
            if len(ps) > 1 or depth > 6 or ps[0][1] is None:
                return None
            up = prefix_of(ps[0][0], depth + 1)
            return None if up is None else _join_path(up, ps[0][1])

        for e in out:
            if e.kind == "http" and isinstance(e.decl, Fn) and e.path is not None and e.decl.id in parents:
                pre = prefix_of(e.decl.id)
                if pre is None:
                    e.name = _http_name(e.method, _join_path("…", e.path))
                elif pre:
                    e.name = _http_name(e.method, _join_path(pre, e.path))
    # the same route registered twice (two mounts of one handler) stays two entries; exact duplicates collapse
    seen: dict[tuple, Entry] = {}
    uniq = []
    for e in out:
        key = (e.kind, e.name, e.file, e.line, tuple(sorted(t.id for t in e.targets)))
        if key in seen:
            continue
        seen[key] = e
        uniq.append(e)
    return uniq


def _build_graph(ix: Index, langs: dict[str, Lang], entries: list[Entry]) -> dict[int, list[int]]:
    targets = {t.id for e in entries for t in e.targets}
    # a handler passed by name to something that is not a known registration call (`App::new().service(item)`)
    # is not a call from the function that wires it up: the entry point already says how it is reached
    # (a workflow that names an activity keeps its edge: that is how the activity is run)
    handlers = {t.id for e in entries if e.kind == "http" for t in e.targets}
    callers: dict[int, set[int]] = defaultdict(set)
    # (callee, caller) -> number of implementations, for an edge that exists only because one call through an
    # interface or a base class was followed to several definitions of the method: a guess, not a fact
    guessed: dict[tuple[int, int], int] = {}
    certain: set[tuple[int, int]] = set()
    named: dict[tuple[int, int], int] = {}     # (callee, caller) -> line where the caller names the function as a value
    called: set[tuple[int, int]] = set()
    for fn in ix.fns:
        lang = langs.get(fn.lang)
        if lang is None:
            continue
        if fn.calls:
            memo: dict[tuple, list[Fn]] = {}
            for call in fn.calls:
                key = (call[0], call[1], call[2], call[4])
                hit = memo.get(key)
                if hit is None:
                    ix.by_name = False
                    try:
                        found = lang.resolve(fn, call)
                    except Exception:
                        if DEBUG:
                            raise
                        ix.errors += 1
                        found = []
                    hit = memo[key] = (found, ix.by_name)
                found, by_name = hit
                owners = {(t.file.rpartition("/")[0] if t.lang == "go" else "", t.container)
                          for t in found if t.container and t.id not in getattr(lang, "abstract", ()) and not t.abstract}
                fan = len(owners) if len(owners) > 1 and len({t.name for t in found}) == 1 else 0
                fan = fan or ix.fanout.get((fn.id, call[1]), 0)
                if not fan and by_name and found:
                    fan = -len(found)       # negative: matched by method name, the receiver's type unknown
                for t in found:
                    if t.id != fn.id and not (call[0] == "r" and t.id in handlers):
                        callers[t.id].add(fn.id)
                        if call[0] == "r":
                            named.setdefault((t.id, fn.id), call[3])
                        else:
                            called.add((t.id, fn.id))
                        if fan:
                            guessed[(t.id, fn.id)] = max(fan, guessed.get((t.id, fn.id), fan))
                        else:
                            certain.add((t.id, fn.id))
            if not KEEP_CALLS:
                fn.calls = []
        # a function defined inside another is taken to run when the outer one does,
        # unless it is itself an entry point (a route handler declared inside a setup function)
        if fn.lex is not None and not fn.lex.module and not fn.inline and fn.id not in targets and not fn.container:
            callers[fn.id].add(fn.lex.id)
        elif fn.inline and fn.lex is not None and fn.id not in targets:
            callers[fn.id].add(fn.lex.id)
    for (callee, caller), _label in ix.framework_edges.items():      # stated as guesses: nothing in the source makes the call
        if (callee, caller) not in certain:
            callers[callee].add(caller)
            guessed.setdefault((callee, caller), 1)
    ix.guessed = {k: n for k, n in guessed.items() if k not in certain}
    ix.named_only = {k: n for k, n in named.items() if k not in called}     # edges only because the caller names the function
    return {k: sorted(v) for k, v in callers.items()}


from ..runsonce import RUNS_ONCE_PATH  # noqa: E402

# These programs exercise library code whose real callers live outside the repo.
_EXERCISE_PATH = re.compile(r"(?:^|/)(?:bench(?:es|marks?)?|loadtests?|load_tests|examples?|samples?|demos?)/", re.I)


def _assign_roles(sites: list[dict], roles: PathRoles, commands: set[str]) -> None:
    undecided = []
    for s in sites:
        kinds = s["_kinds"]
        by_path = roles.of(s["file"])
        if s["is_test"]:
            s["role"], s["role_basis"] = "test", "path"
        elif RUNS_ONCE_PATH.search(s["file"]):
            s["role"], s["role_basis"] = "migration", "path"     # migrations, seeds, backfills: run once, whatever reaches them
        elif s["kind"] == "sql_file":
            if by_path:
                s["role"] = by_path
            elif s.get("statement") == "ddl":
                s["role"] = "migration"
            else:
                undecided.append(s)
        elif "http" in kinds:
            s["role"], s["role_basis"] = "app", "entry_point"
        elif kinds & JOB_KINDS:
            s["role"], s["role_basis"] = "job", "entry_point"
        elif s["_starts"] & commands:
            s["role"], s["role_basis"] = "app", "entry_point"
            s["published_commands"] = sorted(s["_starts"] & commands)
        elif by_path:
            s["role"] = by_path
        elif s["_starts"] and all(_EXERCISE_PATH.search(f) for f in s["_starts"]):
            # Keep the observed call paths, but don't infer the library's role
            # from an example or benchmark, or propagate it to adjacent files.
            undecided.append(s)
        elif kinds:
            # reached only from programs: a service's `main` makes it app code, unless every
            # program that reaches it lives in a scripts or tools directory
            started = {roles.of(f) for f in s["_starts"]}
            if started and "" not in started:
                s["role"] = "tooling" if started == {"tooling"} else "script"
            else:
                s["role"] = "app" if "main" in kinds else "script"
            s["role_basis"] = "entry_point"
        else:
            undecided.append(s)
    # no origin and no telling path: take the role of the code around it, when that is clear
    by_file: dict[str, Counter] = defaultdict(Counter)
    by_dir: dict[str, Counter] = defaultdict(Counter)
    for s in sites:
        if s["role_basis"] == "entry_point" and s["kind"] != "sql_file":
            by_file[s["file"]][s["role"]] += 1
            by_dir[os.path.dirname(s["file"])][s["role"]] += 1
    for s in undecided:
        if s["kind"] == "sql_file":
            continue
        for counts in (by_file.get(s["file"]), by_dir.get(os.path.dirname(s["file"]))):
            if counts:
                role, n = counts.most_common(1)[0]
                if n * 3 >= sum(counts.values()) * 2:
                    s["role"] = role
                    break


try:        # TypeScript / JavaScript live in their own file and register themselves in LANGS
    from . import origins_ts  # noqa: E402,F401
except ImportError:     # a grammar that is not installed must not stop discovery
    pass
for _mod in ("origins_kt", "origins_rb", "origins_ex"):     # Kotlin, Ruby, Elixir: the same, one file each
    try:
        __import__(f"codecop.discover.{_mod}")
    except ImportError:
        pass
