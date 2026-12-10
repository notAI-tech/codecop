"""Lifting for TypeScript and JavaScript (proof level "snippet"): what lift.py does for Python, by the syntax tree
(tree-sitter). Nothing here imports or runs repository code, and nothing of the repository is installed.

`lift(root, file, names)` collects, from `file`, the top-level declarations the wanted names use (functions, classes,
constants, enums), and what those use in turn. An import of one of Node's own modules is kept; a name imported from another
file of the repository (a relative path, or a path alias a tsconfig states) is lifted from that file the same way (to `max_depth` files away); types are
left where they are (the exec container removes them: exec_harness/child.mjs). The result is one ES module that exports
the wanted names.

Refused (`{"cannot": code, "why": ...}`, the finding's `exec_could_not_run` / `cannot_lift`): an import through a path alias
no tsconfig or jsconfig `paths` entry explains (`@/...`, `~/...`, `#...` of a bundler or of package.json `imports`:
`path_alias`; an alias a tsconfig states is followed like a relative path), JSX (`jsx`) in the lifted lines (decorators are
left out of the lifted text: a decorated class runs as a plain class, its injected dependencies passed to its constructor),
a whole repository module used as an object (`import * as m`, `require('./m')`: `module_object`), a name the other
file does not declare at its top level (a re-export, a default export under another name: `unresolved`), two different
declarations under one name (`name_conflict`), a file read, program or connection in the lifted lines (`io_in_helper` in
the wanted function, `io_on_import` elsewhere), over `max_lines` (`too_long`), deeper than `max_depth` (`too_deep`).

A third-party package the lifted lines import is returned in `imports`: the exec container has no packages for Node yet, so
exec.Exec.run ends such a snippet `dependency_missing` with the package's name.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from .discover.base import read_text
from .exec import TYPESCRIPT_FILES
from .lift import Cannot

# Node's own modules (a `node:` prefix always is one)
BUILTIN = {"assert", "async_hooks", "buffer", "child_process", "cluster", "console", "constants", "crypto", "dgram", "diagnostics_channel",
           "dns", "domain", "events", "fs", "http", "http2", "https", "inspector", "module", "net", "os", "path", "perf_hooks",
           "process", "punycode", "querystring", "readline", "repl", "stream", "string_decoder", "sys", "timers", "tls", "tty",
           "url", "util", "v8", "vm", "wasi", "worker_threads", "zlib"}
SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".mjs", ".cjs", ".jsx")
DECLS = ("function_declaration", "generator_function_declaration", "class_declaration", "abstract_class_declaration",
         "lexical_declaration", "variable_declaration", "enum_declaration")
TYPE_ONLY = ("type_alias_declaration", "interface_declaration", "ambient_declaration")
IO = re.compile(r"\b(?:readFileSync|writeFileSync|readFile|writeFile|appendFileSync|readdirSync|existsSync|createReadStream|"
                r"createWriteStream|execSync|execFileSync|spawnSync|spawn|fetch|createConnection|createServer)\s*\(")
REQUIRE = re.compile(r"\brequire\s*\(\s*['\"]([^'\"]+)['\"]\s*\)")


def _t(n) -> str:
    return n.text.decode("utf-8", "replace") if n is not None else ""


def _decorators(node) -> list:
    return [c for c in _walk(node) if c.type == "decorator"]


def _plain(node) -> str:
    """The declaration's text with its decorators (class, member, parameter) left out, line breaks kept: Node's type
    stripping cannot run them, and what they do (framework wiring, validation metadata) is not the code under proof."""
    data, start, out = node.text, node.start_byte, []
    at = 0
    for d in sorted(_decorators(node), key=lambda d: d.start_byte):
        a, b = d.start_byte - start, d.end_byte - start
        if a < at:
            continue
        out += [data[at:a], b"\n" * data[a:b].count(b"\n")]
        at = b
    out.append(data[at:])
    return b"".join(out).decode("utf-8", "replace")


def _walk(node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(n.children))


def package_of(spec: str) -> str:
    parts = spec.split("/")
    return "/".join(parts[:2]) if spec.startswith("@") and len(parts) > 1 else parts[0]


def _join(directory: str, rest: str) -> str | None:
    """`directory/rest` without `.` and `..`; None when it leaves the repository."""
    parts: list[str] = []
    for p in f"{directory}/{rest}".split("/"):
        if p == "..":
            if not parts:
                return None
            parts.pop()
        elif p not in (".", ""):
            parts.append(p)
    return "/".join(parts)


class _Module:
    """One file: its top-level declarations by name and its imports by local name."""

    def __init__(self, root: Path, rel: str, text: str | None = None):
        from .kinds.regex.extract import parser
        self.rel = rel
        src = text if text is not None else read_text(Path(root) / rel)
        if src is None:
            raise Cannot("unresolved", rel)
        tree = parser("tsx" if rel.endswith((".tsx", ".jsx", ".js", ".mjs", ".cjs")) else "ts").parse(src.encode())
        self.defs: dict[str, object] = {}                       # name -> the declaration node
        self.imports: dict[str, tuple[str, str, str]] = {}      # local name -> (specifier, exported name | default | *, statement)
        self.default = ""                                       # the name `export default` gives, when it is a declaration's
        for st in tree.root_node.named_children:
            if st.type == "import_statement":
                self._import(st)
                continue
            node = st
            if st.type == "export_statement":
                node = st.child_by_field_name("declaration")
                if node is None:
                    v = st.child_by_field_name("value")         # `export default name`
                    if v is not None and v.type == "identifier":
                        self.default = _t(v)
                    continue
                if any(c.type == "default" for c in st.children):
                    self.default = _t(node.child_by_field_name("name"))
            if node.type in ("lexical_declaration", "variable_declaration"):
                for d in node.named_children:
                    if d.type == "variable_declarator":
                        nm = d.child_by_field_name("name")
                        for x in ([nm] if nm is not None and nm.type == "identifier" else
                                  [c for c in _walk(nm) if c.type in ("identifier", "shorthand_property_identifier_pattern")] if nm is not None else []):
                            self.defs.setdefault(_t(x), node)
            elif node.type in DECLS:
                nm = node.child_by_field_name("name")
                if nm is not None:
                    self.defs.setdefault(_t(nm), node)

    def _import(self, st) -> None:
        if re.match(r"import\s+type\b", _t(st)):
            return
        src = st.child_by_field_name("source")
        spec = _t(src).strip("'\"`")
        text = _t(st)
        for c in _walk(st):
            if c.type == "import_specifier":
                if re.match(r"type\s", _t(c)):
                    continue
                nm, al = c.child_by_field_name("name"), c.child_by_field_name("alias")
                self.imports[_t(al or nm)] = (spec, _t(nm), text)
            elif c.type == "namespace_import":
                ids = [x for x in c.named_children if x.type == "identifier"]
                if ids:
                    self.imports[_t(ids[-1])] = (spec, "*", text)
            elif c.type == "import_clause":
                for x in c.named_children:
                    if x.type == "identifier":
                        self.imports[_t(x)] = (spec, "default", text)


class Lifter:
    def __init__(self, root: Path, *, max_lines: int = 400, max_depth: int = 3, stand_ins=(), stubbed=(), texts: dict | None = None):
        self.root, self.max_lines, self.max_depth = Path(root), max_lines, max_depth
        # as lift.Lifter: names left to CodeCop's prelude, never lifted (an import binding one is dropped); `stubbed`: packages
        # whose imported names are all such stand-ins; `texts`: files read from these texts (a fix applied in memory)
        self.stand_ins, self.stubbed, self.texts = set(stand_ins or ()), set(stubbed or ()), dict(texts or {})
        self.mods: dict[str, _Module] = {}
        self.kept: dict[str, str] = {}                  # an import statement kept as written -> its specifier
        self.third_party: set[str] = set()
        self.out: list[tuple[str, str, object]] = []    # (file, name, node) in the order to emit (what is used first)
        self.seen: dict[str, tuple[str, int]] = {}      # name -> (file, start byte)
        self.done: set[tuple[str, int]] = set()
        self.aliases: list[str] = []                    # `const local = name;` for a default import under another name
        self.spans: dict[str, set[tuple[int, int]]] = {}
        self._paths: list[tuple[str, str]] | None = None

    def mod(self, rel: str) -> _Module:
        if rel not in self.mods:
            self.mods[rel] = _Module(self.root, rel, self.texts.get(rel))
        return self.mods[rel]

    def aliases_of(self) -> list[tuple[str, str]]:
        """(prefix, directory) of the path aliases the repository's tsconfig / jsconfig files state (`paths`, with their
        `baseUrl`; the first target of each), longest prefix first. Read as text: nothing is evaluated."""
        if self._paths is None:
            out = {}
            for pat in ("tsconfig*.json", "jsconfig.json", "*/tsconfig*.json", "*/jsconfig.json", "*/*/tsconfig*.json"):
                for p in sorted(self.root.glob(pat))[:40]:
                    text = read_text(p) or ""
                    m = re.search(r'"paths"\s*:\s*\{(.*?)\}', text, re.S)
                    if not m or "node_modules" in p.parts:
                        continue
                    base = re.search(r'"baseUrl"\s*:\s*"([^"]*)"', text)
                    here = (p.parent.relative_to(self.root) / (base.group(1) if base else ".")).as_posix()
                    for key, target in re.findall(r'"([^"]+)"\s*:\s*\[\s*"([^"]+)"', m.group(1)):
                        if key.rstrip("*"):
                            out.setdefault(key.rstrip("*"), _join(here, target.rstrip("*")))
            self._paths = sorted(out.items(), key=lambda kv: -len(kv[0]))
        return self._paths

    def kind_of(self, spec: str) -> str:
        """builtin | relative | alias | package."""
        if spec.startswith("node:") or spec.split("/")[0] in BUILTIN:
            return "builtin"
        if spec.startswith("."):
            return "relative"
        if spec.startswith(("@/", "~/", "#", "/")) or any(spec.startswith(a) for a, _ in self.aliases_of()):
            return "alias"
        return "package"

    def repo_file(self, spec: str, here: str) -> str | None:
        """The repository file an import names: a relative path, or a path alias a tsconfig states. None when there is none."""
        if spec.startswith("."):
            base = _join(Path(here).parent.as_posix(), spec)
        else:
            base = next((_join(d, spec[len(a):]) for a, d in self.aliases_of() if spec.startswith(a)), None)
        if base is None:
            return None
        stem = re.sub(r"\.(?:m|c)?js$", "", base)       # `./x.js` written for `./x.ts`
        for cand in [base] + [b + s for b in dict.fromkeys((base, stem)) for s in SUFFIXES] + [f"{base}/index{s}" for s in SUFFIXES]:
            if (self.root / cand).is_file() and cand.endswith(SUFFIXES):
                return cand
        return None

    def left(self, m: _Module, name: str) -> bool:
        """A name the prelude stands in for: named so, or imported from a stubbed package."""
        imp = m.imports.get(name)
        return name in self.stand_ins or bool(imp and imp[0] and package_of(imp[0]) in self.stubbed)

    def need(self, rel: str, name: str, depth: int) -> None:
        if depth > self.max_depth:
            raise RecursionError
        m = self.mod(rel)
        if depth and self.left(m, name):
            return
        node = m.defs.get(name)
        if node is not None:
            key = (rel, node.start_byte)
            if key in self.done:
                return
            had = self.seen.get(name)
            if had and had != key:
                raise Cannot("name_conflict", name)
            self.seen[name] = key
            self.done.add(key)
            text = _plain(node)
            inside = {(d.start_byte, d.end_byte) for d in _decorators(node)}
            for c in _walk(node):
                if c.type in ("jsx_element", "jsx_self_closing_element", "jsx_fragment"):
                    raise Cannot("jsx", f"{name} in {rel}")
            for spec in REQUIRE.findall(text):
                kind = self.kind_of(spec)
                if kind in ("relative", "alias"):
                    raise Cannot("module_object", spec)
                if kind == "package":
                    self.third_party.add(package_of(spec))
            used = {_t(c) for c in _walk(node) if c.type in ("identifier", "shorthand_property_identifier")
                    and not any(a <= c.start_byte < b for a, b in inside)}
            for u in sorted(used):
                if u != name and (u in m.defs or u in m.imports) and not self.left(m, u):
                    self.need(rel, u, depth)
            self.out.append((rel, name, node))
            self.spans.setdefault(rel, set()).add((node.start_point[0] + 1, node.end_point[0] + 1))
            return
        if name not in m.imports:
            raise Cannot("unresolved", f"{name} in {rel}")
        spec, exported, text = m.imports[name]
        kind = self.kind_of(spec)
        if kind in ("builtin", "package"):
            self.kept[text] = spec
            if kind == "package":
                self.third_party.add(package_of(spec))
            return
        f = self.repo_file(spec, rel)
        if not f:
            raise Cannot("path_alias" if kind == "alias" else "unresolved", spec)
        if exported == "*":
            raise Cannot("module_object", spec)
        target = self.mod(f).default if exported == "default" else exported
        if not target or target not in self.mod(f).defs:
            raise Cannot("unresolved", f"{exported} of {spec}")
        self.need(f, target, depth + 1)
        if target != name:
            self.aliases.append(f"const {name} = {target};")


def lift(root: Path, rel: str, names: list[str], *, helper: str = "", max_lines: int = 400, max_depth: int = 3, more=(), stand_ins=(),
         stubbed=(), texts: dict | None = None, io_in_functions: bool = False) -> dict:
    """{code, imports, spans, lines, sha256, typescript} or {cannot, why}. `names` are exported from the snippet (`helper`,
    the wanted function, is one of them: the argument lift.lift takes too). I/O in a lifted function is `io_in_helper`
    (unless `io_in_functions`: the general prover stands in for what a function calls), in a constant's initialiser (it
    would run on import) `io_on_import`. `more`: (file, name) pairs of other files to lift too; `stand_ins`, `stubbed`,
    `texts`: as Lifter's."""
    lf = Lifter(Path(root), max_lines=max_lines, max_depth=max_depth, stand_ins=stand_ins, stubbed=stubbed, texts=texts)
    try:
        for n in names:
            lf.need(rel, n, 0)
        for f2, n in more or ():
            lf.need(f2, n, 0)
        for text in lf.kept:
            m = re.match(r"import\s+(.*?)\s+from\b", text, re.S)
            bound = set(re.findall(r"[A-Za-z_$][\w$]*", re.sub(r"[\w$]+\s+as\b", "", m.group(1)))) if m else set()
            if bound & lf.stand_ins:
                raise Cannot("name_conflict", f"{', '.join(sorted(bound & lf.stand_ins))}: imported in a kept line and stood in")
        for f, name, node in lf.out:
            text = _plain(node)
            if IO.search(text):
                runs_on_import = node.type in ("lexical_declaration", "variable_declaration") and "=>" not in text and "function" not in text
                if runs_on_import or not io_in_functions:
                    raise Cannot("io_on_import" if runs_on_import else "io_in_helper", name)
    except Cannot as c:
        return {"cannot": c.code, "why": c.why[:120]}
    except RecursionError:
        return {"cannot": "too_deep", "why": ""}
    except (OSError, ValueError) as e:
        return {"cannot": "unresolved", "why": type(e).__name__}
    parts = sorted(lf.kept) + [""] if lf.kept else []
    parts += [_plain(node) + "\n" for _, _, node in lf.out] + lf.aliases + [f"export {{ {', '.join(dict.fromkeys(names))} }};"]
    code = "\n".join(parts) + "\n"
    nlines = len(code.splitlines())
    if nlines > max_lines:
        return {"cannot": "too_long", "why": str(nlines)}
    spans = {k: sorted([a, b] for a, b in v) for k, v in lf.spans.items()}
    spans = {rel: spans.pop(rel), **spans} if rel in spans else spans
    return {"code": code, "imports": sorted(lf.third_party), "spans": spans, "lines": nlines,
            "sha256": hashlib.sha256(code.encode()).hexdigest(), "typescript": any(f.endswith(TYPESCRIPT_FILES) for f in spans)}


__all__ = ["lift", "Lifter", "package_of"]
