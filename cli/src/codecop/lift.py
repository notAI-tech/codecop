"""Lifting (proof level b, "lifted snippet"): the lines a finding is about, copied out of the repository by the syntax tree
into one module the exec container runs (exec.py). Nothing here imports or runs repository code.

`lift(root, file, names, expr=...)` collects, from `file`, the top-level definitions the wanted names and the build
expression use (classes, functions, module constants), and what those use in turn: standard-library and third-party
imports are kept as imports (the third-party ones are installed in the container, wheels only), a name imported from
another module of the repository is lifted from that module's file the same way (to `lift_max_depth` files away; a
`module.Name` use of a repository module becomes `Name`). No module of the repository is imported.

Refused (`{"cannot": code}`): a name that resolves nowhere (`unresolved`), a whole repository module used as an object
(`module_object`), two different definitions under one name (`name_conflict`), I/O or a start-up side effect where the
lifted code would run it on import (a module constant or a class body that opens a file, connects, starts a program:
`io_on_import`) or in the helper itself (`io_in_helper`), a star import (`star_import`), more than `lift_max_lines` lines
(`too_long`), deeper than `lift_max_depth` (`too_deep`). Every refusal is `exec_could_not_run` / `cannot_lift` to the
finding.
"""

from __future__ import annotations

import ast
import builtins
import hashlib
import sys
from pathlib import Path

from .discover.base import read_text

BUILTINS = set(dir(builtins)) | {"__file__", "__name__", "__doc__"}
STDLIB = set(getattr(sys, "stdlib_module_names", ()))
IO_CALLS = {"open", "urlopen", "create_connection", "create_engine", "create_async_engine", "connect", "Popen", "run_command",
            "system", "popen", "check_output", "check_call", "read_text", "read_bytes", "write_text", "write_bytes", "listdir",
            "scandir", "walk", "glob", "makedirs", "mkdir", "remove", "unlink", "rmtree", "getaddrinfo", "Redis", "from_url",
            "client", "resource", "MongoClient", "load_dotenv"}
IO_MODULES = {"requests", "httpx", "aiohttp", "subprocess", "socket", "urllib", "boto3", "redis", "psycopg", "psycopg2", "asyncpg",
              "sqlite3", "pymongo", "shutil"}


class Cannot(Exception):
    def __init__(self, code: str, why: str = ""):
        super().__init__(code)
        self.code, self.why = code, why


class _Module:
    def __init__(self, root: Path, rel: str, text: str | None = None):
        self.rel = rel
        src = text if text is not None else read_text(Path(root) / rel)
        if src is None:
            raise Cannot("unresolved", rel)
        self.src = src
        self.tree = ast.parse(src)
        self.defs: dict[str, ast.AST] = {}
        self.imports: dict[str, tuple[str, str | None, int]] = {}
        self.future = any(isinstance(n, ast.ImportFrom) and n.module == "__future__" for n in self.tree.body)
        self.star = False
        for st in self._top(self.tree.body):
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.defs[st.name] = st
            elif isinstance(st, (ast.Assign, ast.AnnAssign)):
                for t in (st.targets if isinstance(st, ast.Assign) else [st.target]):
                    for n in ast.walk(t):
                        # only a name the statement binds: `stripe.api_key = ...` sets an attribute, it never defines `stripe`
                        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                            self.defs[n.id] = st
            elif isinstance(st, ast.Import):
                for a in st.names:
                    self.imports[a.asname or a.name.split(".")[0]] = (a.name if a.asname else a.name.split(".")[0], None, 0)
            elif isinstance(st, ast.ImportFrom) and st.module != "__future__":
                for a in st.names:
                    if a.name == "*":
                        self.star = True
                        continue
                    self.imports[a.asname or a.name] = (st.module or "", a.name, st.level or 0)

    @staticmethod
    def _top(body):
        """Top-level statements, looking into `if TYPE_CHECKING:` / `try:` blocks of imports."""
        for st in body:
            if isinstance(st, ast.If):
                yield from _Module._top(st.body)
                yield from _Module._top(st.orelse)
            elif isinstance(st, ast.Try):
                yield from _Module._top(st.body)
                for h in st.handlers:
                    yield from _Module._top(h.body)
            else:
                yield st


def _bound(node) -> set[str]:
    out = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            out.add(n.id)
        elif isinstance(n, ast.arg):
            out.add(n.arg)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n is not node:
            out.add(n.name)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for a in n.names:
                out.add(a.asname or a.name.split(".")[0])
        elif isinstance(n, ast.ExceptHandler) and n.name:
            out.add(n.name)
    return out


def free_names(node) -> set[str]:
    used = {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
    if isinstance(node, (ast.Assign, ast.AnnAssign)):
        # a module constant binds only inside itself: comprehension targets and lambda parameters
        inner = {x.id for n in ast.walk(node) if isinstance(n, ast.comprehension) for x in ast.walk(n.target) if isinstance(x, ast.Name)}
        inner |= {a.arg for n in ast.walk(node) if isinstance(n, ast.Lambda) for a in ast.walk(n.args) if isinstance(a, ast.arg)}
    else:
        inner = _bound(node)
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        inner.discard(node.name)
    return {u for u in used - inner if u not in BUILTINS}


def annotation_strings(node) -> set[str]:
    """Names written as strings in annotations (forward references): `items: list["Item"]`."""
    out = set()
    anns = [n.annotation for n in ast.walk(node) if isinstance(n, (ast.AnnAssign, ast.arg)) and n.annotation is not None]
    anns += [n.returns for n in ast.walk(node) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.returns is not None]
    for a in anns:
        for c in ast.walk(a):
            if isinstance(c, ast.Constant) and isinstance(c.value, str) and c.value.isidentifier():
                out.add(c.value)
    return out - BUILTINS


def _io(node, *, top_only: bool) -> bool:
    """A call that does I/O: anywhere in node, or (top_only) outside the function bodies inside it."""
    stack = [node]
    while stack:
        n = stack.pop()
        if top_only and n is not node and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(n, ast.Call):
            f = n.func
            name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
            base = f
            while isinstance(base, ast.Attribute):
                base = base.value
            if name in IO_CALLS or (isinstance(base, ast.Name) and base.id in IO_MODULES):
                return True
        stack.extend(ast.iter_child_nodes(n))
    return False


class _Rewrite(ast.NodeTransformer):
    """`mod.Name` of a repository module imported as an object -> `Name` (lifted from that module)."""

    def __init__(self, aliases: dict[str, str]):
        self.aliases = aliases
        self.used: list[tuple[str, str]] = []

    def visit_Attribute(self, node):
        self.generic_visit(node)
        if isinstance(node.value, ast.Name) and node.value.id in self.aliases and isinstance(node.ctx, ast.Load):
            self.used.append((self.aliases[node.value.id], node.attr))
            return ast.copy_location(ast.Name(id=node.attr, ctx=ast.Load()), node)
        return node


class Lifter:
    def __init__(self, root: Path, *, max_lines: int = 400, max_depth: int = 3, stand_ins=(), texts: dict | None = None):
        self.root = Path(root)
        # names left to CodeCop's prelude (a stand-in for a database session, a model, a framework module), never lifted;
        # `texts`: files read from these texts instead of the checkout (a fix applied to a copy in memory)
        self.stand_ins, self.texts = set(stand_ins or ()), dict(texts or {})
        self.max_lines, self.max_depth = int(max_lines), int(max_depth)
        self.mods: dict[str, _Module] = {}
        self.chosen: dict[str, tuple[str, int]] = {}      # name -> (file, line): one definition per name
        self.order: list[tuple[str, ast.AST]] = []
        self.seen: set[tuple[str, int]] = set()
        self.import_lines: dict[str, str] = {}             # bound name -> the import statement
        self.third_party: set[str] = set()
        self.future = False
        self.spans: dict[str, list[list[int]]] = {}
        self._pkg_roots: list[Path] | None = None

    def mod(self, rel: str) -> _Module:
        if rel not in self.mods:
            try:
                self.mods[rel] = _Module(self.root, rel, self.texts.get(rel))
            except SyntaxError:
                raise Cannot("unresolved", rel) from None
        return self.mods[rel]

    # where a module of the repository is ---------------------------------------------------------------------------------
    def _roots(self) -> list[Path]:
        if self._pkg_roots is None:
            roots = [self.root]
            for d in ("src", "server", "backend", "app", "api", "lib"):
                if (self.root / d).is_dir():
                    roots.append(self.root / d)
            self._pkg_roots = roots
        return self._pkg_roots

    def repo_file(self, module: str, level: int, here: str) -> str | None:
        parts = module.split(".") if module else []
        bases = []
        if level:
            base = Path(here).parent
            for _ in range(level - 1):
                base = base.parent
            bases = [self.root / base]
        else:
            bases = list(self._roots())
            # a package of the repository found by walking up from the importing file (a project nested in a folder)
            p = (self.root / here).parent
            while p != self.root and self.root in p.parents:
                bases.append(p)
                p = p.parent
        for b in bases:
            cand = b.joinpath(*parts)
            for f in (cand.with_suffix(".py") if parts else None, cand / "__init__.py"):
                if f is not None and f.is_file():
                    try:
                        return str(f.resolve().relative_to(self.root.resolve()))
                    except ValueError:
                        return None
        return None

    def is_repo_top(self, top: str, here: str) -> bool:
        return self.repo_file(top, 0, here) is not None or any((b / top).is_dir() for b in self._roots())

    # the walk ------------------------------------------------------------------------------------------------------------
    def need(self, rel: str, name: str, depth: int) -> None:
        if depth and name in self.stand_ins:
            return
        m = self.mod(rel)
        if name in m.defs:
            node = m.defs[name]
            key = (rel, node.lineno)
            prev = self.chosen.get(name)
            if prev and prev != key:
                other = self.mod(prev[0]).defs.get(name)
                if isinstance(node, (ast.Assign, ast.AnnAssign)) and other is not None and ast.dump(other) == ast.dump(node):
                    return      # the same constant written in two files (`logger = logging.getLogger(__name__)`): one of them
                raise Cannot("name_conflict", name)
            self.chosen[name] = key
            if key in self.seen:
                return
            self.seen.add(key)
            self.future = self.future or m.future
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and _io(node, top_only=False):
                raise Cannot("io_on_import", f"{rel}:{node.lineno}")
            if isinstance(node, ast.ClassDef) and _io(node, top_only=True):
                raise Cannot("io_on_import", f"{rel}:{node.lineno}")
            rw = _Rewrite(self.module_aliases(m, rel))
            new = rw.visit(ast.fix_missing_locations(ast.parse(ast.unparse(node)).body[0]))
            moved = {a for _, a in rw.used}
            for name2 in sorted(free_names(new) - moved):
                self.resolve(rel, name2, depth)
            for name2 in sorted(annotation_strings(new) - free_names(new) - moved):
                try:
                    self.resolve(rel, name2, depth)
                except Cannot as c:
                    if c.code != "unresolved":
                        raise
            for f2, attr in rw.used:
                if depth + 1 > self.max_depth:
                    raise Cannot("too_deep", attr)
                self.need(f2, attr, depth + 1)
            self.order.append((rel, new))
            start = min([d.lineno for d in getattr(node, "decorator_list", [])] + [node.lineno])
            self.spans.setdefault(rel, []).append([start, getattr(node, "end_lineno", node.lineno) or node.lineno])
            return
        self.resolve(rel, name, depth)

    def resolve(self, rel: str, name: str, depth: int) -> None:
        m = self.mod(rel)
        if name in BUILTINS or name in self.stand_ins:
            return
        if name in m.defs:
            self.need(rel, name, depth)
            return
        if name in m.imports:
            mod_, attr, lvl = m.imports[name]
            top = (mod_ or "").split(".")[0]
            if attr is None:                    # import X / import X.Y as Z: a whole module
                if lvl == 0 and (top in STDLIB or not self.is_repo_top(top, rel)):
                    self._keep_import(name, f"import {mod_} as {name}" if name != mod_.split('.')[0] else f"import {mod_}", top)
                    return
                raise Cannot("module_object", name)
            if lvl == 0 and top in STDLIB:
                self._keep_import(name, f"from {mod_} import {attr}" + (f" as {name}" if name != attr else ""), top)
                return
            f = self.repo_file(mod_, lvl, rel) if (lvl or self.is_repo_top(top, rel)) else None
            if f is None and (lvl or self.is_repo_top(top, rel)):
                if self.repo_file(f"{mod_}.{attr}" if mod_ else attr, lvl, rel):
                    raise Cannot("module_object", name)
                raise Cannot("unresolved", name)
            if f is None:
                self._keep_import(name, f"from {mod_} import {attr}" + (f" as {name}" if name != attr else ""), top)
                return
            if self.repo_file(f"{mod_}.{attr}" if mod_ else attr, lvl, rel):
                raise Cannot("module_object", name)     # its `mod.Name` uses were rewritten; a bare use is the module itself
            if depth + 1 > self.max_depth:
                raise Cannot("too_deep", name)
            if attr != name:
                raise Cannot("name_conflict", name)     # an alias of a lifted definition: kept simple, refused
            self.need(f, attr, depth + 1)
            return
        if m.star:
            raise Cannot("star_import", name)
        raise Cannot("unresolved", name)

    def module_aliases(self, m: _Module, rel: str) -> dict[str, str]:
        """Names bound to a whole repository module in `m` -> that module's file."""
        out = {}
        for a, (mod_, attr, lvl) in m.imports.items():
            if attr is None:
                if lvl == 0 and not self.is_repo_top(mod_.split(".")[0], rel):
                    continue
                f = self.repo_file(mod_, lvl, rel)
            else:
                f = self.repo_file(f"{mod_}.{attr}" if mod_ else attr, lvl, rel)
            if f:
                out[a] = f
        return out

    def _keep_import(self, name: str, line: str, top: str) -> None:
        prev = self.import_lines.get(name)
        if prev and prev != line:
            raise Cannot("name_conflict", name)
        if name in self.chosen:
            raise Cannot("name_conflict", name)
        self.import_lines[name] = line
        if top not in STDLIB and top != "__future__":
            self.third_party.add(top)


def lift(root: Path, rel: str, names: list[str], *, expr: str = "", extra: str = "", max_lines: int = 400, max_depth: int = 3,
         helper: str = "", more=(), stand_ins=(), texts: dict | None = None) -> dict:
    """{code, imports (third-party top-level names), spans {file: [[a, b]]}, lines, sha256} or {cannot, why}.
    `names`: top-level names of `rel` to lift; `expr`: an expression evaluated in the lifted module (`_codecop_build()`
    returns it); `helper`: the function whose body must hold no I/O; `extra`: CodeCop's own lines appended; `more`: (file,
    name) pairs of other files to lift too; `stand_ins`, `texts`: as Lifter's."""
    lf = Lifter(root, max_lines=max_lines, max_depth=max_depth, stand_ins=stand_ins, texts=texts)
    try:
        m = lf.mod(rel)
        for n in names:
            lf.need(rel, n, 0)
        for f2, n in more or ():
            lf.need(f2, n, 0)
        expr_src = ""
        if expr:
            rw = _Rewrite(lf.module_aliases(m, rel))
            try:
                e = rw.visit(ast.parse(expr, mode="eval"))
            except SyntaxError:
                raise Cannot("unresolved", "expr") from None
            for f2, attr in rw.used:
                lf.need(f2, attr, 1)
            for n in sorted(free_names(e.body) - {a for _, a in rw.used}):
                lf.resolve(rel, n, 0)
            expr_src = ast.unparse(e.body)
        if helper:
            node = m.defs.get(helper)
            if not isinstance(node, ast.FunctionDef):
                raise Cannot("unresolved", helper)
            if _io(node, top_only=False):
                raise Cannot("io_in_helper", f"{rel}:{node.lineno}")
    except Cannot as c:
        return {"cannot": c.code, "why": c.why[:120]}
    except RecursionError:
        return {"cannot": "too_deep", "why": ""}
    parts = (["from __future__ import annotations"] if lf.future else []) + sorted(set(lf.import_lines.values()))
    body = [ast.unparse(n) for _, n in lf.order]
    code = "\n".join(parts) + "\n\n\n" + "\n\n\n".join(body) + "\n"
    if expr_src:
        code += f"\n\ndef _codecop_build():\n    return {expr_src}\n"
    if extra:
        code += "\n\n" + extra.strip() + "\n"
    nlines = sum(b - a + 1 for sp in lf.spans.values() for a, b in sp)
    if nlines > lf.max_lines:
        return {"cannot": "too_long", "why": str(nlines)}
    return {"code": code, "imports": sorted(lf.third_party), "spans": {k: sorted(v) for k, v in lf.spans.items()}, "lines": nlines,
            "sha256": hashlib.sha256(code.encode()).hexdigest()}


__all__ = ["lift", "Lifter", "Cannot", "free_names"]
