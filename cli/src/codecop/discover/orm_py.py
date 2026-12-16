"""Python ORM discovery: the shared part.

Database access through an ORM never shows up as SQL text, so the string-based extractor in python.py cannot see
it. This module indexes a project's Python modules once (imports, classes, functions) with the standard `ast`
parser, hands that index to the per-library translators (orm_django.py, orm_sqlalchemy.py) and returns their
sites: RawSite records with `resolution = "orm"` and an `orm` object, whose SQL is synthesised from the call and
the library's model metadata.

Rules every translator follows: real tables and columns only (never a guess), a «run-time part» marker for
anything decided when the program runs, one site per statement the ORM sends, and a count of every call seen
and every call not translated with the reason, reported in `summary.orm_calls`.
"""

from __future__ import annotations

import ast
import re
import warnings
from collections import Counter
from pathlib import Path

from .base import RawSite, is_test_path, trim

# ---- settings (every limit is a setting: `[discover]` in codecop.toml) ------------------------------------------
DEFAULTS = {
    "orm": True,                    # translate ORM calls at all
    "orm_helper_depth": 6,          # helper functions followed when a queryset or statement is built through calls
    "orm_marker_chars": 2000,       # longest source expression kept inside one «run-time part»
    "orm_max_sql_chars": 60_000,    # a synthesised statement longer than this is not emitted (counted instead)
    "orm_max_relation_depth": 12,   # relation hops followed in one lookup path (a__b__c ...)
    "orm_lazy_loads": True,         # emit sites for lazy relation access (the N+1 shape)
    "orm_reexport_depth": 12,       # `from x import y` hops followed to find where a name is defined
    "orm_generic_models": 4,        # a generic repository class used with at most this many models is read once per model
    "orm_tests": False,             # also read test files (several times the work and memory; the rank stage skips test sites)
}
SETTINGS = dict(DEFAULTS)


def apply_settings(settings: dict | None) -> None:
    SETTINGS.clear()
    SETTINGS.update(DEFAULTS)
    for k in DEFAULTS:
        if settings and k in settings:
            SETTINGS[k] = type(DEFAULTS[k])(settings[k])


# ---- small helpers ---------------------------------------------------------------------------------------------
def dotted(node: ast.AST | None) -> str | None:
    """`a.b.c` for a Name / Attribute chain, else None."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


_SRC: dict[int, tuple] = {}      # node id -> (node, text): the node is held so its id is never reused


def src(node: ast.AST) -> str:
    hit = _SRC.get(id(node))
    if hit is not None and hit[0] is node:
        return hit[1]
    try:
        text = ast.unparse(node)
    except Exception:       # a node the unparser cannot write is simply not shown
        text = "?"
    _SRC[id(node)] = (node, text)
    return text


def marker(text: str) -> str:
    """A «run-time part». The text is the source expression, whitespace-normalised so formatting never moves an id."""
    text = " ".join(str(text).split()).replace("«", "<").replace("»", ">")
    # Python source inside a run-time part must not read as SQL of some engine: `{name: Type}` is a ClickHouse
    # parameter and `::` a Postgres cast to the engine guess, which looks at the whole text
    text = text.replace("{", "(").replace("}", ")").replace("::", ": :")
    n = SETTINGS["orm_marker_chars"]
    if len(text) > n:
        text = text[: n - 1] + "…"
    return "«" + text + "»"


def unmark(sql: str) -> str:
    """The same text with its run-time parts written bare, for use inside another run-time part."""
    return sql.replace("«", "").replace("»", "")


def sql_literal(value) -> str | None:
    if value is None:
        return "NULL"
    if value is True:
        return "TRUE"
    if value is False:
        return "FALSE"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    return None


def const(node: ast.AST | None):
    """(True, value) for a literal constant (including negative numbers and tuples/lists of constants)."""
    if isinstance(node, ast.Constant) and not isinstance(node.value, (bytes, type(Ellipsis))):
        return True, node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) and isinstance(node.operand, ast.Constant) \
            and isinstance(node.operand.value, (int, float)):
        return True, -node.operand.value
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        vals = [const(e) for e in node.elts]
        if all(ok for ok, _ in vals):
            return True, [v for _, v in vals]
    return False, None


def str_const(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def kwarg(call: ast.Call, name: str) -> ast.AST | None:
    for k in call.keywords:
        if k.arg == name:
            return k.value
    return None


# ---- the project index -----------------------------------------------------------------------------------------
class Cls:
    __slots__ = ("mod", "name", "node", "bases", "base_exprs", "assigns", "annots", "methods", "inner", "outer", "qual")

    def __init__(self, mod: "Mod", node: ast.ClassDef, outer: "Cls | None" = None):
        self.mod, self.name, self.node, self.outer = mod, node.name, node, outer
        self.qual = (outer.qual + "." if outer else "") + node.name
        self.base_exprs = list(node.bases)
        self.bases = [dotted(b) or dotted(b.value) if isinstance(b, ast.Subscript) else dotted(b) for b in node.bases]
        self.assigns: dict[str, ast.AST] = {}
        self.annots: dict[str, ast.AST] = {}
        self.methods: dict[str, ast.FunctionDef] = {}
        self.inner: dict[str, Cls] = {}
        for st in node.body:
            if isinstance(st, ast.Assign):
                for t in st.targets:
                    if isinstance(t, ast.Name):
                        self.assigns[t.id] = st.value
            elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                self.annots[st.target.id] = st.annotation
                if st.value is not None:
                    self.assigns[st.target.id] = st.value
            elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.methods.setdefault(st.name, st)
            elif isinstance(st, ast.ClassDef):
                self.inner[st.name] = Cls(mod, st, self)

    def __repr__(self) -> str:
        return f"<Cls {self.mod.rel}:{self.qual}>"


class Mod:
    __slots__ = ("rel", "parts", "tree", "imports", "stars", "classes", "funcs", "assigns", "is_test", "is_pkg", "text")

    def __init__(self, rel: str, tree: ast.Module, text: str):
        self.rel, self.tree, self.text = rel, tree, text
        # Extensionless commands may import models, but are not importable themselves.
        p = (rel[:-3] if rel.endswith(".py") else rel + "<command>").split("/")
        self.is_pkg = p[-1] == "__init__"
        if self.is_pkg:
            p = p[:-1]
        self.parts = tuple(p)
        self.imports: dict[str, tuple[int, str, str | None]] = {}   # local name -> (relative level, module, attribute)
        self.stars: list[tuple[int, str]] = []
        self.classes: dict[str, Cls] = {}
        self.funcs: dict[str, ast.FunctionDef] = {}
        self.assigns: dict[str, ast.AST] = {}
        self.is_test = is_test_path(rel)
        self._index()

    def _index(self) -> None:
        for st in self.tree.body:
            self._top(st)
        # imports inside functions and `if TYPE_CHECKING:` blocks name the same things
        for node in _statements(self.tree.body):
            if isinstance(node, ast.Import):
                for a in node.names:
                    if a.asname:
                        self.imports.setdefault(a.asname, (0, a.name, None))
                    else:
                        self.imports.setdefault(a.name.split(".")[0], (0, a.name.split(".")[0], None))
            elif isinstance(node, ast.ImportFrom):
                for a in node.names:
                    if a.name == "*":
                        self.stars.append((node.level, node.module or ""))
                    else:
                        self.imports.setdefault(a.asname or a.name, (node.level, node.module or "", a.name))

    def _top(self, st: ast.stmt) -> None:
        if isinstance(st, ast.ClassDef):
            self.classes.setdefault(st.name, Cls(self, st))
        elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self.funcs.setdefault(st.name, st)
        elif isinstance(st, ast.Assign):
            for t in st.targets:
                if isinstance(t, ast.Name):
                    self.assigns[t.id] = st.value
        elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.value is not None:
            self.assigns[st.target.id] = st.value
        elif isinstance(st, (ast.If, ast.Try)):
            for sub in list(st.body) + list(getattr(st, "orelse", [])):
                self._top(sub)


def _statements(body: list):
    """Every statement of a module, at any depth (function and class bodies, branches), without visiting expressions."""
    stack = list(reversed(body))
    while stack:
        st = stack.pop()
        yield st
        for name in ("body", "orelse", "finalbody"):
            sub = getattr(st, name, None)
            if isinstance(sub, list):
                stack.extend(reversed(sub))
        for h in getattr(st, "handlers", ()):
            stack.extend(reversed(h.body))
        for c in getattr(st, "cases", ()):
            stack.extend(reversed(c.body))


class Project:
    """Every parsed module, and name resolution across them."""

    def __init__(self) -> None:
        self.mods: dict[str, Mod] = {}
        self.by_suffix: dict[tuple[str, ...], list[Mod]] = {}
        self.unparsed: list[str] = []
        self._mro: dict[int, list[Cls]] = {}
        self._ext: dict[int, list[str]] = {}

    def add(self, rel: str, text: str) -> None:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            self.unparsed.append(rel)
            return
        mod = Mod(rel, tree, text)
        self.mods[rel] = mod
        for i in range(len(mod.parts)):
            self.by_suffix.setdefault(mod.parts[i:], []).append(mod)

    def module(self, name: str | tuple, near: Mod | None = None) -> Mod | None:
        parts = tuple(name.split(".")) if isinstance(name, str) else tuple(name)
        if not parts or parts == ("",):
            return None
        found = self.by_suffix.get(parts)
        if not found:
            return None
        # `import sqlalchemy` is not the project's `utils/sqlalchemy.py`: a module answers to a dotted name only
        # from a source root, that is when the directory above the name is not itself a package
        found = [m for m in found if m.parts == parts or not self._is_package(m.parts[: len(m.parts) - len(parts)])]
        if not found:
            return None
        if len(found) == 1:
            return found[0]
        # several roots hold a module by this name: the one that is the whole path, then the one nearest
        exact = [m for m in found if m.parts == parts]
        if len(exact) == 1:
            return exact[0]
        if near is not None:
            def shared(m: Mod) -> int:
                n = 0
                for a, b in zip(m.rel.split("/"), near.rel.split("/")):
                    if a != b:
                        break
                    n += 1
                return n
            best = sorted(found, key=lambda m: (-shared(m), len(m.parts), m.rel))
            if shared(best[0]) > shared(best[1]):
                return best[0]
        apps = [m for m in found if not m.is_test]
        if len(apps) == 1:
            return apps[0]
        shortest = sorted(found, key=lambda m: (len(m.parts), m.rel))
        return shortest[0] if len(shortest[0].parts) < len(shortest[1].parts) else None

    def _is_package(self, parts: tuple) -> bool:
        return bool(parts) and "/".join(parts) + "/__init__.py" in self.mods

    def _import_target(self, mod: Mod, level: int, module: str) -> tuple[str, ...] | None:
        if level == 0:
            return tuple(module.split(".")) if module else None
        base = mod.parts if mod.is_pkg else mod.parts[:-1]
        if level > 1:
            base = base[: len(base) - (level - 1)] if level - 1 <= len(base) else ()
        return base + (tuple(module.split(".")) if module else ())

    def resolve(self, mod: Mod, name: str, depth: int = 0):
        """What a dotted name means in a module: ("class", Cls) | ("func", Mod, def) | ("module", Mod) |
        ("value", Mod, expr) | ("external", "pkg.mod.Name") | None."""
        if depth > SETTINGS["orm_reexport_depth"] or not name:
            return None
        head, _, rest = name.partition(".")
        got = None
        if head in mod.classes:
            got = ("class", mod.classes[head])
        elif head in mod.funcs:
            got = ("func", mod, mod.funcs[head])
        elif head in mod.imports:
            level, module, attr = mod.imports[head]
            target = self._import_target(mod, level, module)
            if attr is None:
                m = self.module(target, mod) if target else None
                got = ("module", m) if m is not None else ("external", module)
            else:
                sub = self.module(target + (attr,), mod) if target else None
                m = self.module(target, mod) if target else None
                if m is mod and mod.is_pkg and attr == head and sub is not None:
                    # In a package initializer, `from . import models` binds the child
                    # module. Following the import back to this initializer recurses.
                    got = ("module", sub)
                elif m is not None and (attr in m.classes or attr in m.funcs or attr in m.imports or attr in m.assigns):
                    got = self.resolve(m, attr, depth + 1)
                elif sub is not None:
                    got = ("module", sub)
                elif m is not None:
                    got = self._star(m, attr, depth + 1)
                else:
                    got = ("external", ".".join(target or ()) + "." + attr if level == 0 else None) if level == 0 else None
        elif head in mod.assigns:
            got = ("value", mod, mod.assigns[head])
        else:
            got = self._star(mod, head, depth + 1)
        if not rest or got is None:
            return got
        if got[0] == "module":
            m = got[1]
            sub = self.module(m.parts + (rest.split(".")[0],), m)
            if rest.split(".")[0] not in m.classes and rest.split(".")[0] not in m.imports and sub is not None:
                tail = rest.partition(".")[2]
                return self.resolve_in(sub, tail, depth + 1) if tail else ("module", sub)
            return self.resolve(m, rest, depth + 1)
        if got[0] == "class":
            cls = got[1]
            for part in rest.split("."):
                cls = cls.inner.get(part) if cls is not None else None
            return ("class", cls) if cls is not None else None
        if got[0] == "external":
            return ("external", (got[1] or "") + "." + rest)
        if got[0] == "value":
            # `X = SomeClass` aliases, then the attribute
            inner = dotted(got[2])
            if inner and inner != name:
                return self.resolve(got[1], inner + "." + rest, depth + 1)
        return None

    def resolve_in(self, mod: Mod, name: str, depth: int = 0):
        return self.resolve(mod, name, depth)

    def _star(self, mod: Mod, name: str, depth: int):
        for level, module in mod.stars:
            target = self._import_target(mod, level, module)
            m = self.module(target, mod) if target else None
            if m is not None and m is not mod and depth <= SETTINGS["orm_reexport_depth"]:
                if name in m.classes or name in m.funcs or name in m.imports or name in m.assigns or m.stars:
                    got = self.resolve(m, name, depth + 1)
                    if got is not None:
                        return got
        return None

    def resolve_class(self, mod: Mod, name: str | None) -> Cls | None:
        got = self.resolve(mod, name) if name else None
        seen = 0
        while got is not None and got[0] == "value" and seen < 5:     # `Base = Other` aliases
            inner = dotted(got[2])
            if not inner:
                return None
            got = self.resolve(got[1], inner)
            seen += 1
        return got[1] if got is not None and got[0] == "class" else None

    def external(self, mod: Mod, name: str | None) -> str | None:
        """The full outside name (`django.db.models.Model`) a dotted name stands for, when it is not the project's."""
        got = self.resolve(mod, name) if name else None
        if got is not None and got[0] == "external":
            return got[1]
        return None

    def mro(self, cls: Cls) -> list[Cls]:
        """The class and its project bases, nearest first (depth-first, left to right: close enough to the C3 order
        for looking up attributes)."""
        cached = self._mro.get(id(cls))
        if cached is not None:
            return cached
        out: list[Cls] = []
        ext: list[str] = []
        self._mro[id(cls)] = out          # a cycle sees the partial list and stops
        stack = [cls]
        seen: set[int] = set()
        while stack:
            c = stack.pop(0)
            if id(c) in seen:
                continue
            seen.add(id(c))
            out.append(c)
            nxt = []
            for expr, name in zip(c.base_exprs, c.bases):
                target = expr
                # `Base.from_queryset(QS)` / `Generic[T]` / `with_metaclass(Meta, Base)`: the class inside
                while isinstance(target, ast.Call) and isinstance(target.func, ast.Attribute):
                    target = target.func.value
                if isinstance(target, ast.Subscript):
                    target = target.value
                nm = dotted(target) or name
                base = self.resolve_class(c.mod, nm) if nm else None
                if base is not None:
                    nxt.append(base)
                elif nm:
                    ext.append(self.external(c.mod, nm) or nm)
            stack = nxt + stack
        self._ext[id(cls)] = ext
        return out

    def external_bases(self, cls: Cls) -> list[str]:
        self.mro(cls)
        return self._ext.get(id(cls), [])

    def find_method(self, cls: Cls, name: str) -> tuple[Cls, ast.FunctionDef] | None:
        for c in self.mro(cls):
            if name in c.methods:
                return c, c.methods[name]
        return None

    def find_attr(self, cls: Cls, name: str) -> tuple[Cls, ast.AST] | None:
        for c in self.mro(cls):
            if name in c.assigns:
                return c, c.assigns[name]
        return None


# ---- counting ---------------------------------------------------------------------------------------------------
class Stats:
    """Per library: calls seen, sites emitted, calls not translated and why."""

    def __init__(self, library: str):
        self.library = library
        self.seen = 0
        self.translated = 0
        self.sites = 0
        self.by_operation: Counter = Counter()
        self.reasons: Counter = Counter()
        self.examples: dict[str, list[str]] = {}
        self.extra: dict = {}

    def miss(self, reason: str, where: str = "") -> None:
        self.reasons[reason] += 1
        if where:
            ex = self.examples.setdefault(reason, [])
            ex.append(where)        # every one is kept in memory for sampling; the summary lists the first few

    def to_dict(self) -> dict:
        missed = sum(self.reasons.values())
        return {
            "calls_seen": self.seen, "calls_translated": self.translated, "calls_not_translated": missed,
            "share_translated": round(self.translated / self.seen, 3) if self.seen else None,
            "sites_emitted": self.sites,
            "sites_by_operation": dict(self.by_operation.most_common()),
            "not_translated_reasons": dict(self.reasons.most_common()),
            "not_translated_examples": {k: v[:5] for k, v in sorted(self.examples.items(), key=lambda kv: -len(kv[1]))},
            **self.extra,
        }


class Emitter:
    """Collects RawSite records for one library."""

    def __init__(self, stats: Stats):
        self.stats = stats
        self.sites: list[RawSite] = []
        self._seen: set[tuple] = set()

    def emit(self, mod: Mod, node: ast.AST, symbol: str, sql: str, *, sink: str, in_loop: bool, model: str,
             operation: str, confidence: str, notes: str = "", engine: str = "", is_test: bool | None = None) -> bool:
        if len(sql) > SETTINGS["orm_max_sql_chars"]:
            self.stats.miss("statement longer than orm_max_sql_chars", f"{mod.rel}:{node.lineno}")
            return False
        line = getattr(node, "lineno", 1)
        key = (mod.rel, line, getattr(node, "col_offset", 0), sql, operation)
        if key in self._seen:
            return False
        self._seen.add(key)
        orm = {"library": self.stats.library, "model_or_table": model, "operation": operation, "confidence": confidence}
        if notes:
            orm["notes"] = notes
        self.sites.append(RawSite(
            file=mod.rel, line=line, end_line=getattr(node, "end_lineno", line) or line, language="python", kind="call",
            sink=trim(sink, 80), symbol=symbol, sql=sql, resolution="orm", expr=trim(src(node)), in_loop=in_loop,
            engine_hint=engine, is_test=mod.is_test if is_test is None else is_test, known_sink=True, orm=orm))
        self.stats.sites += 1
        self.stats.by_operation[operation] += 1
        return True


# ---- driver -----------------------------------------------------------------------------------------------------
LAST_SUMMARY: dict = {}
LAST_TABLES: list = []
# cheap test that a project uses one of the ORMs at all: without it nothing is parsed
_ANY_ORM = re.compile(rb"\bdjango\b|\bsqlalchemy\b|\bsqlmodel\b|\balembic\b|\bprisma|\bpeewee\b|\bplayhouse\b|\bsupabase\b|\bpostgrest\b")


def extract(root: Path, sources: dict[str, bytes], settings: dict | None = None, *, consume: bool = False) -> list[RawSite]:
    """Called by python.extract with the sources it already read. Returns the ORM sites of the project.
    `consume`: the caller has no further use for `sources`; each file's bytes are let go as its module is
    built, so the bytes and the syntax trees are not all held at once."""
    global LAST_SUMMARY, LAST_TABLES
    LAST_SUMMARY, LAST_TABLES = {}, []
    _SRC.clear()
    if not SETTINGS["orm"]:
        return []
    if not any(_ANY_ORM.search(data) for data in sources.values()):
        return []
    project = Project()
    tests_skipped = 0
    for rel in list(sources):
        data = sources.pop(rel) if consume else sources[rel]
        if not rel.endswith(".py") and Path(rel).suffix:
            continue
        if not SETTINGS["orm_tests"] and is_test_path(rel):
            tests_skipped += 1
            continue
        project.add(rel, data.decode("utf-8", "replace"))
    from . import orm_django, orm_py_peewee, orm_py_prisma, orm_py_supabase, orm_sqlalchemy

    sites: list[RawSite] = []
    calls: dict = {}
    tables: list = []
    for lib in (orm_django, orm_sqlalchemy, orm_py_prisma, orm_py_peewee, orm_py_supabase):
        got, stats, tabs = lib.run(root, project)
        sites.extend(got)
        tables.extend(tabs)
        if stats.seen or stats.sites or tabs:
            calls[stats.library] = stats.to_dict()
            calls[stats.library]["tables_from_models"] = len(tabs)
            calls[stats.library]["files_read"] = len(project.mods)
            calls[stats.library]["files_not_parsed"] = len(project.unparsed)
            # test files are left out unless `orm_tests = true` under [discover]: said here so it is never silent
            calls[stats.library]["test_files_not_read"] = tests_skipped
    if calls:
        LAST_SUMMARY = {"orm_calls": calls}
    LAST_TABLES = tables
    _SRC.clear()
    return sites


def summary_extras() -> dict:
    return dict(LAST_SUMMARY)


def tables() -> list:
    """Table definitions read from ORM models and migrations during the last `extract`."""
    return list(LAST_TABLES)
