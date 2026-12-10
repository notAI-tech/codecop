"""Lifting for Go (the general prover, generalgo.py): what lift.py does for Python, by the syntax tree (tree-sitter). Nothing
here imports, builds or runs repository code.

`lift(root, file, names)` collects, from the package of `file` (every non-test file of its directory), the top-level
declarations the wanted names use (functions, types, vars, const groups; a method `Type.Method`) and what those use in
turn; a method of a lifted type is lifted when its name is used (a selector, an interface's method). A name of another
package of the module (`pkg.Name`, the module path read from go.mod) is lifted from that package the same way (up to
`max_depth` packages away) and becomes `Name` (`<package>_Name` when two packages declare it). Everything ends in one
`package main`, one output file per repository file, each with only the standard-library imports its lines still use.

Rewritten, because Go cannot be patched at run time: `time.Now/Since/Until` to the harness's frozen clock, the
`math/rand` and `math/rand/v2` top-level functions and `crypto/rand.Read/Reader/Int/Text` to seeded ones (exec_harness/
child.go). A third-party `alias.Name` becomes `alias_Name`: the sandbox downloads no modules, so the prelude declares it
(a stand-in). A repository name in `stand_ins` is not lifted (the prelude declares it under its plain name).

Refused (`{"cannot": code, "why": ...}`): no go.mod (`no_module`), a name no package declares (`unresolved`), two
different packages' imports under one local name in the lifted code (`name_conflict`), cgo (`cgo`), a package-level var
whose initialiser opens a file, connection or program (`io_on_import`), over `max_lines` (`too_long`), deeper than
`max_depth` (`too_deep`).
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from .discover.base import read_text
from .lift import Cannot

TIME = {"Now": "codecopNow", "Since": "codecopSince", "Until": "codecopUntil"}
MATH_RAND = {"Int", "Intn", "Int31", "Int31n", "Int63", "Int63n", "Uint32", "Uint64", "Float32", "Float64", "Perm", "Shuffle", "Read",
             "NormFloat64", "ExpFloat64", "Seed"}
RAND_V2 = {"Int", "IntN", "Int32", "Int32N", "Int64", "Int64N", "Uint", "UintN", "Uint32", "Uint32N", "Uint64", "Uint64N", "Float32",
           "Float64", "Perm", "Shuffle", "NormFloat64", "ExpFloat64"}
CRYPTO_RAND = {"Read": "codecopCryptoRead", "Reader": "codecopCryptoReader", "Int": "codecopCryptoInt", "Text": "codecopCryptoText"}
# standard-library calls that touch files, programs or the network: refused in a package-level initialiser (it runs at start)
IO_ON_IMPORT = {("os", "Open"), ("os", "OpenFile"), ("os", "ReadFile"), ("os", "Create"), ("os", "WriteFile"), ("os", "ReadDir"),
                ("os/exec", "Command"), ("net", "Dial"), ("net", "Listen"), ("net/http", "Get"), ("net/http", "Post"),
                ("net/http", "ListenAndServe"), ("database/sql", "Open")}
OTHER_OS = re.compile(r"_(windows|darwin|freebsd|openbsd|netbsd|plan9|solaris|js|wasip1|ios|android|aix|dragonfly|illumos)(_\w+)?\.go$")


def _t(n) -> str:
    return n.text.decode("utf-8", "replace") if n is not None else ""


def _walk(node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.children))


SCOPES = ("block", "if_statement", "for_statement", "expression_switch_statement", "type_switch_statement", "select_statement",
          "communication_case", "expression_case", "type_case", "default_case", "func_literal", "function_declaration", "method_declaration")


def _locals(node) -> list[tuple[str, int, int, int]]:
    """(name, where declared, scope start, scope end) of every variable a declaration's body declares: parameters, `:=`,
    var, range, a type switch's alias."""
    out = []
    for n in _walk(node):
        ids = []
        if n.type in ("parameter_declaration", "variadic_parameter_declaration", "var_spec", "const_spec"):
            ids = n.children_by_field_name("name")
        elif n.type in ("short_var_declaration", "range_clause", "receive_statement") and n.child_by_field_name("left") is not None:
            ids = n.child_by_field_name("left").named_children
        elif n.type == "type_switch_statement" and n.child_by_field_name("alias") is not None:
            ids = n.child_by_field_name("alias").named_children
        if not ids:
            continue
        s = n.parent
        while s is not None and s.type not in SCOPES:
            s = s.parent
        if s is None:
            continue
        out += [(_t(i), i.start_byte, s.start_byte, s.end_byte) for i in ids if i.type == "identifier"]
    return out


def _shadowed(locs, name: str, at: int) -> bool:
    return any(n == name and d <= at and a <= at < b for n, d, a, b in locs)


def rewrite(path: str, sel: str) -> str:
    """The harness name a standard-library `pkg.Sel` becomes, or ''."""
    if path == "time":
        return TIME.get(sel, "")
    if path == "math/rand" and sel in MATH_RAND:
        return f"codecopMathRand.{sel}"
    if path == "math/rand/v2" and sel in RAND_V2:
        return f"codecopRandV2.{sel}"
    return CRYPTO_RAND.get(sel, "") if path == "crypto/rand" else ""


def is_std(path: str) -> bool:
    return "." not in path.split("/")[0]


def find_module(root: Path, rel: str) -> tuple[str, str] | None:
    """(the module path, the directory of its go.mod relative to root) for a file: the nearest go.mod above it."""
    d = Path(rel).parent
    while True:
        text = read_text(Path(root) / d / "go.mod")
        if text is not None:
            m = re.search(r"(?m)^\s*module\s+(\S+)", text)
            return (m.group(1).strip('"'), "" if str(d) == "." else d.as_posix()) if m else None
        if str(d) in (".", ""):
            return None
        d = d.parent


class _Unit:
    """One top-level declaration: a function, a method, a type spec, a var spec or a whole const group."""

    def __init__(self, pkg: "_Pkg", file: str, node, prefix: str = ""):
        self.pkg, self.file, self.node, self.prefix = pkg, file, node, prefix
        self.key = (file, node.start_byte)


class _Pkg:
    """One directory's package: its units by name, its methods by receiver type, each file's imports."""

    def __init__(self, root: Path, rel_dir: str, texts: dict):
        from .kinds.regex.extract import parser
        self.dir = rel_dir
        self.name = ""
        self.defs: dict[str, _Unit] = {}
        self.methods: dict[str, dict[str, _Unit]] = {}
        self.imports: dict[str, dict[str, str]] = {}      # file -> local name -> import path
        base = Path(root) / rel_dir
        files = sorted({p.relative_to(root).as_posix() for p in base.glob("*.go") if p.is_file()} |
                       {f for f in texts if Path(f).parent.as_posix() == (rel_dir or ".") and f.endswith(".go")})
        for rel in files:
            if rel.endswith("_test.go") or OTHER_OS.search(rel):
                continue
            src = texts.get(rel) if rel in texts else read_text(Path(root) / rel)
            if src is None or re.search(r"(?m)^//go:build\s+.*\bignore\b", src):
                continue
            tree = parser("go").parse(src.encode())
            self._file(rel, tree.root_node)

    def _file(self, rel: str, root) -> None:
        imps: dict[str, str] = {}
        for st in root.named_children:
            if st.type == "package_clause":
                nm = next((_t(c) for c in st.named_children if c.type == "package_identifier"), "")
                if self.name and nm != self.name:
                    return
                self.name = nm
            elif st.type == "import_declaration":
                for sp in (c for c in _walk(st) if c.type == "import_spec"):
                    path = _t(sp.child_by_field_name("path")).strip('"`')
                    if path == "C":
                        imps["C"] = "C"
                        continue
                    nm = sp.child_by_field_name("name")
                    local = _t(nm) if nm is not None else ""
                    if not local:
                        local = path.rstrip("/").split("/")[-1]
                        if re.fullmatch(r"v\d+", local) and "/" in path:
                            local = path.split("/")[-2]
                        local = re.sub(r"^go-|[-.]go$|\.v\d+$", "", local).replace("-", "_").replace(".", "_")
                    imps[local] = path
            elif st.type == "function_declaration":
                self.defs.setdefault(_t(st.child_by_field_name("name")), _Unit(self, rel, st))
            elif st.type == "method_declaration":
                recv = st.child_by_field_name("receiver")
                typ = next((_t(c) for c in _walk(recv) if c.type == "type_identifier"), "") if recv is not None else ""
                self.methods.setdefault(typ, {}).setdefault(_t(st.child_by_field_name("name")), _Unit(self, rel, st))
            elif st.type == "type_declaration":
                for sp in st.named_children:
                    if sp.type in ("type_spec", "type_alias"):
                        self.defs.setdefault(_t(sp.child_by_field_name("name")), _Unit(self, rel, sp, "type "))
            elif st.type == "var_declaration":
                for sp in (c for c in _walk(st) if c.type == "var_spec"):
                    u = _Unit(self, rel, sp, "var ")
                    for nm in sp.children_by_field_name("name"):
                        self.defs.setdefault(_t(nm), u)
            elif st.type == "const_declaration":
                u = _Unit(self, rel, st)
                for sp in (c for c in st.named_children if c.type == "const_spec"):
                    for nm in sp.children_by_field_name("name"):
                        self.defs.setdefault(_t(nm), u)
        self.imports[rel] = imps


class Lifter:
    def __init__(self, root: Path, module: tuple[str, str], *, max_lines: int = 600, max_depth: int = 3, stand_ins=(), stubbed=(),
                 texts: dict | None = None):
        self.root, self.module, self.mod_dir = Path(root), module[0], module[1]
        self.max_lines, self.max_depth = max_lines, max_depth
        self.stand_ins, self.stubbed, self.texts = set(stand_ins or ()), set(stubbed or ()), dict(texts or {})
        self.pkgs: dict[str, _Pkg] = {}
        self.depth: dict[str, int] = {}
        self.units: dict[tuple, _Unit] = {}             # key -> unit, in the order lifted
        self.types: set[tuple[str, str]] = set()        # (package dir, type name) lifted
        self.fields: set[str] = set()                   # every selector and interface method name the lifted lines use
        self.names: dict[tuple[str, str], str] = {}     # (package dir, name) -> the name in the lifted program
        self.third: dict[str, tuple[str, str]] = {}     # "alias.Name" -> (import path, the name in the program)
        self.aliases: dict[str, str] = {}               # third-party local name -> import path

    def pkg_dir(self, path: str) -> str | None:
        if path == self.module or path.startswith(self.module + "/"):
            rest = path[len(self.module):].strip("/")
            return "/".join(x for x in (self.mod_dir, rest) if x)
        return None

    def pkg(self, rel_dir: str) -> _Pkg:
        if rel_dir not in self.pkgs:
            self.pkgs[rel_dir] = _Pkg(self.root, rel_dir, self.texts)
        return self.pkgs[rel_dir]

    def stood_in(self, p: _Pkg, name: str) -> bool:
        return name in self.stand_ins or f"{p.name}.{name}" in self.stand_ins

    def need(self, p: _Pkg, name: str, depth: int) -> None:
        if self.stood_in(p, name):
            return
        u = p.defs.get(name)
        if u is None:
            raise Cannot("unresolved", f"{name} in {p.dir or '.'}")
        self.add(u, depth)
        if u.prefix == "type ":
            self.types.add((p.dir, name))

    def add(self, u: _Unit, depth: int) -> None:
        if u.key in self.units:
            return
        self.units[u.key] = u
        p, imps = u.pkg, u.pkg.imports.get(u.file, {})
        skip = set()
        locs = _locals(u.node)
        for n in _walk(u.node):
            if n.id in skip:
                continue
            if n.type in ("selector_expression", "qualified_type"):
                op = n.child_by_field_name("operand" if n.type == "selector_expression" else "package")
                sel = n.child_by_field_name("field" if n.type == "selector_expression" else "name")
                if op is None or op.type not in ("identifier", "package_identifier") or _t(op) not in imps \
                        or _shadowed(locs, _t(op), op.start_byte):
                    if sel is not None and sel.type == "field_identifier":
                        self.fields.add(_t(sel))
                    continue
                local, path, name = _t(op), imps[_t(op)], _t(sel)
                if path == "C":
                    raise Cannot("cgo", u.file)
                skip.add(op.id)
                d = self.pkg_dir(path)
                if d is not None:
                    q = self.pkg(d)
                    if name not in q.defs and not self.stood_in(q, name):
                        continue        # a local variable named like the package: not a package's name
                    if d not in self.depth:
                        self.depth[d] = depth + 1
                        if depth + 1 > self.max_depth:
                            raise RecursionError
                    self.need(q, name, self.depth[d])
                elif not is_std(path):
                    if self.aliases.setdefault(local, path) != path:
                        raise Cannot("name_conflict", f"{local}: {self.aliases[local]} and {path}")
                    self.third[f"{local}.{name}"] = (path, f"{local}_{name}")
                elif u.prefix == "var " and (path, name) in IO_ON_IMPORT:
                    raise Cannot("io_on_import", f"{path}.{name} in {u.file}")
            elif n.type in ("identifier", "type_identifier"):
                nm = _t(n)
                if nm in p.defs and p.defs[nm].key != u.key:
                    self.need(p, nm, depth)
            elif n.type == "field_identifier":
                self.fields.add(_t(n))

    def methods(self) -> None:
        """Lift the methods of lifted types whose names the lifted lines use, until nothing new comes."""
        while True:
            before = len(self.units)
            for d, typ in sorted(self.types):
                for name, u in sorted(self.pkgs[d].methods.get(typ, {}).items()):
                    if name in self.fields:
                        self.add(u, self.depth[d])
            if len(self.units) == before:
                return

    def name_all(self, first: str) -> None:
        """The names in the lifted program: the lead's package keeps its own; another package's name is `<package>_Name`
        when it is taken."""
        taken: set[str] = set()
        order = sorted(self.pkgs, key=lambda d: (d != first, self.depth.get(d, 0), d))
        for d in order:
            p = self.pkgs[d]
            for name in sorted(p.defs):
                used = p.defs[name].key in self.units or self.stood_in(p, name)
                if not used:
                    continue
                final = name if name not in taken else f"{p.name}_{name}"
                taken.add(final)
                self.names[(d, name)] = final

    def emit(self, u: _Unit) -> tuple[str, set[str]]:
        """The unit's text with names rewritten, and the import local names it still uses."""
        p, imps = u.pkg, u.pkg.imports.get(u.file, {})
        src = u.node.text
        base = u.node.start_byte
        edits: list[tuple[int, int, str]] = []
        used: set[str] = set()
        locs = _locals(u.node)
        stack = [u.node]
        while stack:
            n = stack.pop()
            if n.type in ("selector_expression", "qualified_type"):
                op = n.child_by_field_name("operand" if n.type == "selector_expression" else "package")
                sel = n.child_by_field_name("field" if n.type == "selector_expression" else "name")
                if op is not None and op.type in ("identifier", "package_identifier") and _t(op) in imps and sel is not None \
                        and not _shadowed(locs, _t(op), op.start_byte):
                    local, path, name = _t(op), imps[_t(op)], _t(sel)
                    d = self.pkg_dir(path)
                    new = None
                    if d is not None and (d, name) in self.names:
                        new = self.names[(d, name)]
                    elif d is None and not is_std(path):
                        new = f"{local}_{name}"
                    elif d is None:
                        new = rewrite(path, name) or None
                        if new is None:
                            used.add(local)
                    if new is not None:
                        edits.append((op.start_byte, sel.end_byte, new))
                        continue
            elif n.type in ("identifier", "type_identifier"):
                final = self.names.get((p.dir, _t(n)))
                if final and final != _t(n):
                    edits.append((n.start_byte, n.end_byte, final))
            stack.extend(n.children)
        out = bytearray(src)
        for a, b, new in sorted(edits, reverse=True):
            out[a - base:b - base] = new.encode()
        return u.prefix + out.decode("utf-8", "replace"), used


def out_name(i: int, rel: str) -> str:
    """The file a repository file's lifted lines go to: never a name go build reads as a test or another platform's."""
    return f"lift{i}_{re.sub(r'[^A-Za-z0-9]+', '_', rel[:-3]).strip('_').lower()}_go.go"


def archive(files: dict[str, str]) -> str:
    """Files as one text (`-- name --` before each): what the exec container unpacks (exec_harness/parent.go)."""
    return "".join(f"-- {k} --\n{v.rstrip()}\n" for k, v in files.items())


def unarchive(text: str) -> dict[str, str]:
    out: dict[str, list[str]] = {}
    cur = None
    for line in text.splitlines():
        m = re.fullmatch(r"-- ([\w.]+) --", line)
        if m:
            cur = m.group(1)
            out[cur] = []
        elif cur is not None:
            out[cur].append(line)
    return {k: "\n".join(v) + "\n" for k, v in out.items()}


def lift(root: Path, rel: str, names: list[str], *, max_lines: int = 600, max_depth: int = 3, more=(), stand_ins=(), stubbed=(),
         texts: dict | None = None) -> dict:
    """{code, files, imports, third_party, spans, lines, sha256} or {cannot, why}. `code` is the lifted files as one archive
    text; `third_party` maps each `alias.Name` the lifted lines use to [import path, its name in the program]. `names`:
    top-level names of `rel`'s package, a method as `Type.Method` (or its bare name when one type of the file has it)."""
    module = find_module(Path(root), rel)
    if module is None:
        return {"cannot": "no_module", "why": "no go.mod above the file"}
    lf = Lifter(Path(root), module, max_lines=max_lines, max_depth=max_depth, stand_ins=stand_ins, stubbed=stubbed, texts=texts)
    first = Path(rel).parent.as_posix()
    first = "" if first == "." else first
    try:
        lf.depth[first] = 0
        p0 = lf.pkg(first)
        wanted = [(p0, n) for n in names] + [(lf.pkg("" if Path(f).parent.as_posix() == "." else Path(f).parent.as_posix()), n)
                                             for f, n in more or ()]
        for p, n in wanted:
            lf.depth.setdefault(p.dir, 1)
            typ, _, meth = n.strip("(*)").replace("(*", "").replace(")", "").rpartition(".")
            if typ and meth:
                u = p.methods.get(typ, {}).get(meth)
                if u is None:
                    raise Cannot("unresolved", f"{n} in {p.dir or '.'}")
                lf.need(p, typ, lf.depth[p.dir])
                lf.add(u, lf.depth[p.dir])
                lf.fields.add(meth)
            elif n in p.defs:
                lf.need(p, n, lf.depth[p.dir])
            else:
                hits = [(t, m[n]) for t, m in p.methods.items() if n in m]
                if len(hits) > 1:
                    hits = [h for h in hits if h[1].file == rel]
                if len(hits) != 1:
                    raise Cannot("unresolved", f"{n} in {p.dir or '.'}")
                lf.need(p, hits[0][0], lf.depth[p.dir])
                lf.add(hits[0][1], lf.depth[p.dir])
                lf.fields.add(n)
        lf.methods()
        lf.name_all(first)
    except Cannot as c:
        return {"cannot": c.code, "why": c.why[:120]}
    except RecursionError:
        return {"cannot": "too_deep", "why": ""}
    except (OSError, ValueError) as e:
        return {"cannot": "unresolved", "why": type(e).__name__}
    by_file: dict[str, list[_Unit]] = {}
    for u in lf.units.values():
        by_file.setdefault(u.file, []).append(u)
    order = sorted(by_file, key=lambda f: (f != rel, f))
    files, spans = {}, {}
    for i, f in enumerate(order):
        texts_, used = [], set()
        for u in sorted(by_file[f], key=lambda x: x.node.start_byte):
            t, us = lf.emit(u)
            texts_.append(t)
            used |= us
            spans.setdefault(f, []).append([u.node.start_point[0] + 1, u.node.end_point[0] + 1])
        imps = lf.pkgs[Path(f).parent.as_posix() if Path(f).parent.as_posix() != "." else ""].imports.get(f, {})
        lines = [f'\t{k} "{imps[k]}"' for k in sorted(used)]
        head = "package main\n\n" + ("import (\n" + "\n".join(lines) + "\n)\n\n" if lines else "")
        files[out_name(i, f)] = head + "\n\n".join(texts_) + "\n"
    code = archive(files)
    nlines = len(code.splitlines())
    if nlines > max_lines:
        return {"cannot": "too_long", "why": str(nlines)}
    return {"code": code, "files": files, "imports": [], "third_party": {k: list(v) for k, v in sorted(lf.third.items())},
            "spans": {k: sorted(v) for k, v in spans.items()}, "lines": nlines, "sha256": hashlib.sha256(code.encode()).hexdigest()}


__all__ = ["lift", "archive", "unarchive", "find_module", "rewrite"]
