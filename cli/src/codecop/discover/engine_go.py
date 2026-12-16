"""Which database a Go call sends its statement to, from where its handle comes from.

`db.QueryContext(ctx, q)` names no engine. What does is the handle `db`: its type (`*sqlstore.DB`, declared in a package
that opens `github.com/mattn/go-sqlite3` and nothing else), the struct field it is read from, the method that returns
it (`s.store.DB()` of a store package that opens SQLite), the `sql.Open("sqlite3", ...)` it was assigned from, or,
for a `*sql.DB` parameter, what every caller in the repository passes for it. A package whose files open one engine
and nothing else speaks for the calls in it whose handle says nothing.

Evidence that names two engines decides nothing: the call keeps no engine, and the project's default is not applied
to it either (`unsure`). Nothing here runs the Go type checker (orm_go_types.Types reads declarations)."""

from __future__ import annotations

import re
from collections import defaultdict

from tree_sitter import Node

from .base import path_engine, receiver_engine
from .go import FUNC_DECL, GoFile, _strip_parens, _txt, call_args, callee_name, param_names, param_type, recv_type

# database/sql driver names, as `sql.Open` takes them
DRIVER_NAMES = {"sqlite3": "sqlite", "sqlite": "sqlite", "libsql": "sqlite", "postgres": "postgres", "pgx": "postgres",
                "pgx/v5": "postgres", "postgresql": "postgres", "cloudsqlpostgres": "postgres", "mysql": "mysql",
                "clickhouse": "clickhouse", "chhttp": "clickhouse", "sqlserver": "mssql", "mssql": "mssql", "oracle": "oracle",
                "godror": "oracle"}
OPENERS = {"Open", "OpenDB", "Connect", "MustConnect", "MustOpen", "ConnectContext"}
# Libraries that rewrite `?` into the driver's own placeholders: in their packages `?` says nothing about the engine.
REBINDERS = ("github.com/jmoiron/sqlx", "gorm.io/gorm", "github.com/jinzhu/gorm", "github.com/uptrace/bun", "xorm.io/xorm",
             "github.com/go-xorm/xorm", "github.com/Masterminds/squirrel", "github.com/doug-martin/goqu", "github.com/huandu/go-sqlbuilder",
             "github.com/volatiletech/sqlboiler")
# How many callers deep a `*sql.DB` parameter is followed. A setting: `[discover] go_handle_depth`.
DEFAULT_DEPTH = 3
DEPTH = DEFAULT_DEPTH
# A `?` that stands where a value goes: after a comparison, an opening parenthesis, a comma, or a keyword that takes a value.
QMARK = re.compile(r"(?:[=<>(,+\-*/]|\b(?:IN|LIKE|ILIKE|LIMIT|OFFSET|BETWEEN|AND|THEN|ELSE|WHEN|VALUES|SET|IS|NOT|GLOB))\s*\?(?![?|&])", re.I)
DOLLAR = re.compile(r"\$\d+")
# a struct field that holds a database handle
HANDLE_FIELD = re.compile(r"\*?\b(?:sql|sqlx|pgxpool|pgx|pgconn)\.(?:DB|Tx|Conn|Pool|Stmt)\b")


def qmark_binds(sql: str | None) -> bool:
    """The statement takes its values as `?` placeholders (outside string literals) and has no `$1`: no PostgreSQL
    driver for database/sql (lib/pq, pgx) accepts it."""
    if not sql or "?" not in sql:
        return False
    text = re.sub(r"'(?:[^']|'')*'", "''", sql)
    return bool(QMARK.search(text)) and not DOLLAR.search(text)


class Handles:
    """The engine of a call's handle, per call; built once per run (go.Ctx.handles)."""

    def __init__(self, ctx):
        self.ctx = ctx
        self._types = None
        self._drivers: dict[str, set[str]] = {}
        self._package: dict[str, tuple[str, str]] = {}
        self._package_sets: dict[str, set[str]] = {}
        self._app_drivers: dict[str, set[str]] = {}
        self._rebinds: dict[str, bool] = {}
        self._shared: dict[str, tuple[str, str] | None] = {}
        self._callers: dict[str, list[tuple[GoFile, Node]]] | None = None
        self._busy: set = set()
        self._memo: dict = {}

    @property
    def types(self):
        if self._types is None:
            from .orm_go_types import Types
            self._types = Types(self.ctx)
        return self._types

    # ---- packages --------------------------------------------------------------------------
    def drivers(self, dir: str) -> set[str]:
        """The engines the package's own files open: driver imports and `sql.Open("<driver>", ...)` names."""
        got = self._drivers.get(dir)
        if got is not None:
            return got
        def opened_by(group) -> set[str]:
            out: set[str] = set()
            for gf in group:
                out |= gf.engines
                for call in gf.calls:
                    eng = self.opened(gf, call)
                    if eng:
                        out.add(eng)
            return out
        files = self.ctx.dir_files.get(dir, ())
        # A test's driver is not the package's when the package's own files open one. When they open none, the
        # tests that open one run the package's statements on it: that engine is the evidence there is (for this
        # package's own calls only: app_drivers is what other packages are judged by).
        app = opened_by([gf for gf in files if not gf.test])
        self._app_drivers[dir] = app
        got = app or opened_by([gf for gf in files if gf.test])
        self._drivers[dir] = got
        return got

    def app_drivers(self, dir: str) -> set[str]:
        """The engines the package's application files (not its tests) open."""
        self.drivers(dir)
        return self._app_drivers.get(dir, set())

    def is_handle_type(self, dir: str, name: str) -> bool:
        """A type of that package that holds a database handle: a struct with a field (or an embedded one) of a
        database/sql, sqlx or pgx handle type, or of another such type of the package."""
        hit = self.types.decls.get(dir, {}).get(name)
        if hit is None:
            return False
        gf, spec = hit
        typ = spec.child_by_field_name("type")
        if typ is None or typ.type != "struct_type":
            return False
        text = gf.src[typ.start_byte:typ.end_byte].decode("utf-8", "replace")
        return bool(HANDLE_FIELD.search(text))

    def opened(self, gf: GoFile, call: Node) -> str:
        """`sql.Open("sqlite3", dsn)`, `sqlx.Connect("postgres", dsn)`: the engine the driver name stands for."""
        name, recv, _ = callee_name(call.child_by_field_name("function"))
        if name not in OPENERS or recv is None or recv.type != "identifier":
            return ""
        path = gf.imports.get(_txt(recv), "")
        if path not in ("database/sql", "github.com/jmoiron/sqlx"):
            return ""
        args = call_args(call)
        if name == "ConnectContext":
            args = args[1:]  # context precedes the SQL driver name
        if not args or args[0].type not in ("interpreted_string_literal", "raw_string_literal"):
            return ""
        return DRIVER_NAMES.get(_txt(args[0]).strip("\"`").lower(), "")

    @staticmethod
    def _shared_store(gf: GoFile) -> tuple[str, str] | None:
        """A single store field initialized with a caller-selected database/sql driver."""
        opened = []
        for call in gf.calls:
            name, recv, _ = callee_name(call.child_by_field_name("function"))
            if name in OPENERS and recv is not None and gf.imports.get(_txt(recv)) == "database/sql":
                opened.append((name, call))
        if len(opened) != 1 or opened[0][0] != "Open":
            return None
        call = opened[0][1]
        args = call_args(call)
        func = gf._top_func(call)
        if not args or func is None or param_type(func, _txt(args[0])) != "string":
            return None
        assign = call.parent.parent if call.parent is not None else None
        left = assign.child_by_field_name("left") if assign is not None else None
        if left is None or not left.named_children:
            return None
        target = left.named_children[0]
        if target.type != "selector_expression":
            return None
        owner = gf._expr_type(target.child_by_field_name("operand"), call)
        return (owner, _txt(target.child_by_field_name("field"))) if owner else None

    def shared_store_call(self, gf: GoFile, call: Node) -> bool:
        """Match a store method using its shared field or a transaction parameter."""
        if gf.rel not in self._shared:
            self._shared[gf.rel] = self._shared_store(gf)
        store = self._shared[gf.rel]
        func = gf._top_func(call)
        if not store or func is None or recv_type(func) != store[0]:
            return False
        _, recv, _ = callee_name(call.child_by_field_name("function"))
        if recv is None:
            return False
        if recv.type == "identifier":
            local = gf._local(_txt(recv), call)
            if local is None or local[2]:
                return False
            decl = local[1]
            if decl.kind == "param":
                return param_type(func, _txt(recv)) == "*sql.Tx" and gf.imports.get("sql") == "database/sql"
            if decl.value is None or decl.value.type != "call_expression" or decl.index > 0:
                return False
            name, recv, _ = callee_name(decl.value.child_by_field_name("function"))
            if name not in ("Begin", "BeginTx") or recv is None:
                return False
        receiver = func.child_by_field_name("receiver")
        if receiver is None or not receiver.named_children:
            return False
        names = receiver.named_children[0].children_by_field_name("name")
        return bool(names and _txt(recv) == f"{_txt(names[0])}.{store[1]}")

    def receiver_driver(self, gf: GoFile, func: Node | None) -> str:
        """An explicit repository receiver, corroborated by a driver or engine-specific path.

        A method on a MySQLDatabase is tied to that implementation even if
        it builds the statement using a portable query builder.
        """
        if func is None or func.type != "method_declaration":
            return ""
        name = recv_type(func)
        match = re.fullmatch(r"(mysql|mariadb|postgres|postgresql|pg|pgx|sqlite3?|clickhouse|mssql)"
                             r"_?(?:db|database|store|repository|repo|connection|conn|pool|client)", name, re.I)
        if not match:
            return ""
        driver = match[1].lower()
        engine = DRIVER_NAMES.get(driver) or {"pg": "postgres", "mariadb": "mysql"}.get(driver, "")
        if not engine or gf.engines - {engine}:
            return ""
        if engine in self.app_drivers(gf.dir) or path_engine(gf.rel) == engine:
            return engine
        return ""

    def package(self, dir: str) -> tuple[str, str]:
        """(engine, unsure) for the calls of a package whose handle says nothing.

        The package's own drivers when they name one engine. A package that opens none speaks through the local
        packages it imports that do (`common/graph` imports `common/sqlstore`, which opens SQLite only). Two engines:
        ("", "the package opens postgres and sqlite")."""
        if dir in self._package:
            return self._package[dir]
        own = {e for e in self.drivers(dir) if e}
        via: set[str] = set()
        if not own:
            # a local package that opens one engine counts only when this package declares a parameter or a field of
            # one of its types (`db *sqlstore.DB`): importing it for anything else says nothing about these calls
            for gf in self.ctx.dir_files.get(dir, ()):
                if gf.test:
                    continue
                text = gf.src.decode("utf-8", "replace")
                for alias, path in gf.imports.items():
                    target = self.ctx.import_dir(gf.dir, path)
                    if target is None or target == dir:
                        continue
                    engines = {e for e in self.app_drivers(target) if e}
                    if not engines:
                        continue
                    used = {m.group(1) for m in re.finditer(rf"\b\w+\s+\*?{re.escape(alias)}\.([A-Z]\w*)\b", text)}
                    if any(self.is_handle_type(target, u) for u in used):
                        via |= engines
        found = own or via
        self._package_sets[dir] = found
        if len(found) == 1:
            out = (next(iter(found)), "")
        elif found:
            out = ("", f"the package {'opens' if own else 'imports packages that open'} {' and '.join(sorted(found))}")
        else:
            out = ("", "")
        self._package[dir] = out
        return out

    def package_engines(self, dir: str) -> set[str]:
        """Every engine the package's evidence names (package())."""
        self.package(dir)
        return set(self._package_sets.get(dir, set()))

    # ---- values ----------------------------------------------------------------------------
    def type_engine(self, ref) -> tuple[str, str]:
        """(engine, how) of a handle type: a driver's own type, or a type declared in a package that opens one engine."""
        if ref is None:
            return "", ""
        t = self.types
        key = t.named(ref)
        if key is not None:
            got = {e for e in self.drivers(key[0]) if e}
            if len(got) == 1:
                return next(iter(got)), f"type {key[1]} of {key[0]}, which opens {next(iter(got))}"
            return "", ""
        ext = t.external(ref)
        if ext is not None:
            eng = self.ctx.import_engine(ext[0])
            if eng:
                return eng, f"type {ext[1]} of {ext[0]}"
        return "", ""

    def value(self, gf: GoFile, node: Node | None, at: Node, depth: int = 0) -> tuple[str, str]:
        """(engine, how) of a handle expression; ("", "") when nothing about it names one."""
        node = _strip_parens(node)
        if node is None or depth > DEPTH + 6:
            return "", ""
        key = (gf.rel, node.id, at.id)
        if key in self._memo:
            return self._memo[key]
        if key in self._busy:
            return "", ""
        self._busy.add(key)
        try:
            out = self._value(gf, node, at, depth)
        finally:
            self._busy.discard(key)
        self._memo[key] = out
        return out

    def _value(self, gf: GoFile, node: Node, at: Node, depth: int) -> tuple[str, str]:
        text = _txt(node)
        named = receiver_engine(text + ".x") if len(text) < 80 else ""
        if named:
            return named, f"the handle is named {text}"
        eng, how = self.type_engine(self.types.type_of(gf, node, at))
        if eng:
            return eng, how
        if node.type == "call_expression":
            opened = self.opened(gf, node)
            if opened:
                return opened, f"opened as {opened}"
            fn = node.child_by_field_name("function")
            _name, recv, _ = callee_name(fn)
            if recv is not None:            # `s.store.DB()`: the handle a store's method returns is that store's
                eng, how = self.value(gf, recv, at, depth + 1)
                if eng:
                    return eng, how
            hit = self.types.callee(gf, node, at)
            if hit is not None:
                got = {e for e in self.drivers(hit[0].dir) if e}
                if len(got) == 1:
                    return next(iter(got)), f"returned by {_name} of {hit[0].dir}, which opens {next(iter(got))}"
            return "", ""
        if node.type == "selector_expression":
            operand = node.child_by_field_name("operand")
            if operand is not None and not (operand.type == "identifier" and _txt(operand) in gf.imports):
                ref = self.types.type_of(gf, operand, at)
                eng, how = self.type_engine(ref)
                if eng:
                    return eng, how
            return "", ""
        if node.type == "identifier":
            local = gf._local(text, at)
            if local is None:
                return "", ""
            _top, decl, later = local
            if decl.kind == "decl" and decl.value is not None:
                values = [decl.value] + [e.value for e in later if e.kind == "assign" and e.value is not None]
                found = {self.value(gf, v, decl.node, depth + 1) for v in values}
                engines = {e for e, _h in found if e}
                if len(engines) == 1:
                    return next(iter(engines)), next(h for e, h in found if e)
                return "", ""
            if decl.kind == "param" and depth < DEPTH:
                return self.callers(gf, decl.node, text, depth)
        return "", ""

    # ---- callers ---------------------------------------------------------------------------
    def _calls_by_name(self) -> dict[str, list[tuple[GoFile, Node]]]:
        if self._callers is None:
            self._callers = defaultdict(list)
            for gf in self.ctx.files.values():
                if gf.test:
                    continue
                for call in gf.calls:
                    name = callee_name(call.child_by_field_name("function"))[0]
                    if name:
                        self._callers[name].append((gf, call))
        return self._callers

    def callers(self, gf: GoFile, func: Node, param: str, depth: int) -> tuple[str, str]:
        """What the callers of `func` pass for its parameter `param`: one engine when every caller that says one
        says the same."""
        if func.type not in FUNC_DECL:
            return "", ""
        names = param_names(func)
        if param not in names:
            return "", ""          # the method's receiver: its type said what it could
        index = names.index(param)
        nm = func.child_by_field_name("name")
        if nm is None:
            return "", ""
        found: dict[str, str] = {}
        for cgf, call in self._calls_by_name().get(_txt(nm), ()):
            hit = self.types.callee(cgf, call, call)
            if hit is None or hit[1].id != func.id or hit[0].rel != gf.rel:
                continue
            args = call_args(call)
            if index >= len(args):
                continue
            eng, how = self.value(cgf, args[index], call, depth + 1)
            if eng:
                found.setdefault(eng, f"{cgf.rel}:{call.start_point[0] + 1} passes {_txt(args[index])[:40]} ({how})")
        if len(found) == 1:
            eng, how = next(iter(found.items()))
            return eng, f"callers pass it: {how}"
        return "", ""

    # ---- one call ----------------------------------------------------------------------------
    def site(self, gf: GoFile, call: Node) -> tuple[str, str]:
        """(engine, how) of the handle a database call is made on; ("", "") when it says nothing."""
        _name, recv, _ = callee_name(call.child_by_field_name("function"))
        if recv is None or (recv.type == "identifier" and _txt(recv) in gf.imports and gf._local(_txt(recv), call) is None):
            return "", ""
        return self.value(gf, recv, call)

    def rebinds(self, gf: GoFile) -> bool:
        """Does this file's package use a library that rewrites `?` placeholders for the driver, itself or through a
        local package it imports (a wrapper of xorm or sqlx: `x base.EngineMigration`)?"""
        if gf.dir in self._rebinds:
            return self._rebinds[gf.dir]

        def uses(dir: str) -> bool:
            return any(p == r or p.startswith(r + "/") for f in self.ctx.dir_files.get(dir, ())
                       for p in [*f.imports.values(), *f.side_imports] for r in REBINDERS)
        found = uses(gf.dir)
        if not found:
            targets = {self.ctx.import_dir(f.dir, p) for f in self.ctx.dir_files.get(gf.dir, ()) for p in f.imports.values()}
            found = any(uses(t) for t in targets if t is not None and t != gf.dir)
        self._rebinds[gf.dir] = found
        return found
