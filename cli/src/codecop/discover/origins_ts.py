"""Call graph and entry points for TypeScript and JavaScript.

Registered with `origins.LANGS` when this module is imported (origins.py imports it last).
Entry-point rules live in `rules/entry_points.toml` under `[typescript]`:

* `[[typescript.call]]`       a registration call: Express / Fastify / Koa / Hono routes, tRPC procedures,
                              BullMQ / pg-boss / node-cron handlers, commander actions
* `[[typescript.new]]`        a constructor that takes a handler: `new Worker("queue", processor)`
* `[[typescript.decorator]]`  NestJS controllers, resolvers, processors, cron and event handlers
* `[[typescript.file]]`       file conventions: Next.js `app/**/route.ts`, `pages/api/**`, SvelteKit `+server.ts`,
                              Nuxt `server/api/**`, Astro `src/pages/**/*.ts`; `method = "$2"` is a group of `match`
                              (the verb in `users.get.ts`), `by_export` names each export rather than the file's route
* `[[typescript.directive]]`  `"use server"` modules: every export is a server action

A call is followed when the name is bound in the file (a declaration, an import, a `require`, a dynamic
`await import()`), when the receiver's type is known (`this`, a constructor-injected field, `new X()`, a
typed parameter, an exported object or class), or when a method name is unique in the repo. Imports are
followed through default exports, `export const x = () =>`, barrels (`export * from`, `export { a } from`),
tsconfig paths, `package.json` subpath imports (`#lib/x`) and workspace packages.
"""

from __future__ import annotations

import os
import re
from collections import defaultdict

from tree_sitter import Node, Parser, Query, QueryCursor

from . import origins
from .origins import Entry, Fn, Lang, _http_name, _join_path, _t, apply_rule
from .tsresolve import EXTS, Resolver
from .typescript import (CLASS_TYPES, INLINE_FUNCS, LANG_TS, LANG_TSX, UNWRAP_TYPES, _unwrap, call_args, decode_string,
                         func_name, is_ts_test, language_for, object_pairs, params_of)

SCAN_QUERY = """
    (function_declaration) @func
    (generator_function_declaration) @func
    (method_definition) @func
    (arrow_function) @afunc
    (function_expression) @afunc
    (call_expression) @call
    (new_expression) @new
    (import_statement) @imp
    (export_statement) @exp
    (class_declaration) @class
    (abstract_class_declaration) @class
    (class) @class
    (interface_declaration) @iface
    (required_parameter) @param
    (optional_parameter) @param
    (variable_declarator value: (new_expression)) @newvar
    (variable_declarator value: (call_expression)) @callvar
    (variable_declarator value: (await_expression (call_expression))) @callvar
    (public_field_definition value: (call_expression)) @callfield
    (variable_declarator name: (object_pattern) value: (identifier)) @destruct
    (variable_declarator name: (object_pattern) value: (member_expression)) @destruct
    (assignment_expression left: (member_expression)) @massign
    (arguments (identifier) @ref)
    (arguments (member_expression) @ref)
    (pair value: (identifier) @ref)
    (pair value: (member_expression) @ref)
    (array (identifier) @ref)
    (shorthand_property_identifier) @ref
    (variable_declarator name: (identifier) value: (yield_expression)) @yieldvar
    (pair value: (call_expression)) @callpair
"""
# a server component rendered by another: `<Stats />` runs `Stats` (TSX only: the TS grammar has no JSX nodes)
JSX_QUERY = """
    (jsx_self_closing_element name: (identifier) @jsx)
    (jsx_opening_element name: (identifier) @jsx)
"""
# Effect: `Layer.effect(Tag, Effect.gen(function* () { ... return { method, ... } }))` and `Layer.succeed(Tag, { ... })`
# provide a service; `const repo = yield* Tag` takes it, so `repo.method()` runs the layer's `method`.
EFFECT_LAYER_CALLS = {"effect", "succeed", "scoped", "sync"}
# Names that may be functions, as a cheap first filter on the calls kept for the graph (a superset is fine).
FN_NAME_RES = (
    re.compile(rb"\bfunction\s*\*?\s*([A-Za-z_$][\w$]*)"),
    re.compile(rb"(?<![\w$])([A-Za-z_$][\w$]*)[ \t]*[:=]\s*(?:async\b\s*)?(?:function\b|\(|<|[A-Za-z_$][\w$.]*\s*(?:=>|[,}(]))"),
    re.compile(rb"(?m)^[ \t]+(?:(?:public|private|protected|static|async|override|readonly|get|set)[ \t]+)*\*?([A-Za-z_$#][\w$]*)[ \t]*(?:<[^>\n]*>)?\("),
)
NOT_FN_NAMES_B = {b"if", b"for", b"while", b"switch", b"catch", b"function", b"return", b"constructor", b"await", b"new", b"typeof"}
RETURN_NEW = re.compile(rb"\breturn\s+new\s+([A-Za-z_$][\w$.]*)\s*[(<]")


def _directive(src: bytes) -> bytes:
    """The directive a module starts with (`"use server"`), after leading comments. b"" when there is none."""
    i, n = 0, len(src)
    while i < n:
        c = src[i: i + 1]
        if c.isspace():
            i += 1
        elif src.startswith(b"//", i):
            j = src.find(b"\n", i)
            i = n if j < 0 else j + 1
        elif src.startswith(b"/*", i):
            j = src.find(b"*/", i)
            i = n if j < 0 else j + 2
        elif c in (b"'", b'"'):
            j = src.find(c, i + 1, i + 40)
            return src[i + 1: j] if j > 0 else b""
        else:
            break
    return b""


SHEBANG = re.compile(rb"^#!.*\b(?:node|tsx|ts-node|bun|deno|zx)\b")
MAIN_GUARD = re.compile(rb"require\.main\s*===?\s*module|import\.meta\.main\b|import\.meta\.url\s*===?\s*[^;\n]*process\.argv")
# Receivers of method calls that are too common to resolve by a repo-wide unique name.
TS_AMBIGUOUS = {
    "then", "catch", "finally", "forEach", "reduce", "includes", "slice", "splice", "concat", "entries", "toJSON",
    "toArray", "on", "off", "once", "use", "pipe", "unsubscribe", "focus", "blur", "click", "onChange", "toISOString",
    "getTime", "toLowerCase", "toUpperCase", "startsWith", "endsWith", "indexOf", "trim", "padStart", "test", "match",
    "exec", "bind", "resolve", "reject", "abort", "destroy", "end", "write", "emit", "addEventListener", "preventDefault",
    "json", "text", "blob", "getItem", "setItem", "removeItem", "refetch", "invalidate", "mutate", "mutateAsync",
    "parse", "safeParse", "optional", "nullable", "extend", "describe", "transform", "refine", "pick", "omit", "merge",
    "query", "mutation", "input", "output", "where", "select", "from", "values", "returning", "limit", "offset",
    "orderBy", "groupBy", "having", "innerJoin", "leftJoin", "execute", "toSQL", "compile", "as", "raw", "ref",
    "findMany", "findFirst", "findUnique", "upsert", "createMany", "updateMany", "deleteMany", "aggregate", "count",
    "handler", "default", "render", "toString", "valueOf", "next", "done", "error", "info", "warn", "debug", "log",
    "start", "stop", "run", "init", "setup", "process", "handle", "get", "set", "has", "add", "delete", "clear",
}


# A call that runs its callback at once: `xs.map(fn)` is not a new function named after the variable it fills.
IMMEDIATE = {"map", "forEach", "flatMap", "filter", "reduce", "some", "every", "find", "findIndex", "sort", "then", "catch",
             "finally", "all", "allSettled", "race", "any", "from", "fromEntries", "entries", "keys", "values", "parse",
             "safeParse", "object", "transaction", "$transaction", "useMemo", "useState", "useRef", "useEffect",
             "useCallback", "useQuery", "useMutation", "describe", "it", "test", "expect", "require", "createContext"}


def _ts_type(text: str) -> str:
    """The class name of a type annotation: `Foo<T> | undefined` -> Foo, `Promise<Foo>` -> Foo."""
    text = text.lstrip(": ").strip()
    while text.startswith(("Promise<", "Awaited<", "Readonly<", "Partial<", "Required<")):
        text = text.split("<", 1)[1]
    text = re.split(r"\s*[|&]\s*", text)[0].strip()
    text = re.sub(r"^(?:readonly\s+|typeof\s+)", "", text)
    m = re.match(r"[A-Za-z_$][\w$.]*", text)
    if not m:
        return ""
    name = m.group(0).split(".")[-1]
    return name if name[:1].isupper() and name not in ("Promise", "Array", "Record", "Map", "Set", "Partial", "Readonly") else ""


def chain_text(node: Node | None, depth: int = 0) -> str:
    """`protectedProcedure.input(z.object({...})).query` -> `protectedProcedure.input().query`."""
    node = _unwrap(node)
    if node is None or depth > 14:
        return "?"
    t = node.type
    if t in ("identifier", "property_identifier", "this", "super"):
        return _t(node)
    if t == "member_expression":
        return chain_text(node.child_by_field_name("object"), depth + 1) + "." + _t(node.child_by_field_name("property"))
    if t == "call_expression":
        return chain_text(node.child_by_field_name("function"), depth + 1) + "()"
    if t == "new_expression":
        return "new " + chain_text(node.child_by_field_name("constructor"), depth + 1) + "()"
    return "?"


def _awaited(call: Node) -> bool:
    """The call's value is awaited: `await (x.get("/p", h()) as T)`."""
    p = call.parent
    while p is not None and p.type in UNWRAP_TYPES:
        p = p.parent
    return p is not None and p.type == "await_expression"


def _chain_root(node: Node | None) -> str:
    node = _unwrap(node)
    for _ in range(20):
        if node is None:
            return ""
        if node.type == "member_expression":
            node = _unwrap(node.child_by_field_name("object"))
        elif node.type == "call_expression":
            node = _unwrap(node.child_by_field_name("function"))
        else:
            break
    return _t(node) if node is not None and node.type in ("identifier", "this") else ""


class TypeScript(Lang):
    name = "typescript"
    exts = EXTS

    def __init__(self, index, rules):
        super().__init__(index, rules)
        self.parsers = {id(LANG_TS): Parser(LANG_TS), id(LANG_TSX): Parser(LANG_TSX)}
        self.queries = {id(LANG_TS): Query(LANG_TS, SCAN_QUERY), id(LANG_TSX): Query(LANG_TSX, SCAN_QUERY + JSX_QUERY)}
        self.client_files: set[str] = set()
        self.call_rules = self._compile("call")
        self.new_rules = self._compile("new")
        self.dec_rules = self._compile("decorator")
        self.file_rules = self._compile("file")
        self.directive_rules = self._compile("directive")
        self.reg_names = {n for _, r in self.call_rules for n in r.get("names", [])}
        self.new_names = {n for _, r in self.new_rules for n in r.get("names", [])}
        router = rules.get("router", {})
        self.mount_names = set(router.get("mount", []))
        self.factory_names = set(router.get("factory", []))
        self.class_prefix = set(router.get("class_prefix", []))
        self.program_dirs = re.compile(rules.get("program_dirs", r"\b\B"))
        self.service_main = re.compile(rules.get("service_main", r"\b\B").encode())
        self.ambiguous = TS_AMBIGUOUS | set(rules.get("ambiguous", []))
        self.resolver: Resolver | None = None
        self.modfn: dict[str, Fn] = {}
        self.imports: dict[str, dict[str, tuple[str | None, str]]] = {}      # file -> local -> (target file, exported name)
        self.exports: dict[str, dict[str, str]] = defaultdict(dict)         # file -> exported name -> local name
        self.reexports: dict[str, list[tuple[dict[str, str] | None, str]]] = defaultdict(list)
        self.top: dict[str, dict[str, Fn]] = defaultdict(dict)              # file -> name -> module-level function
        self.members: dict[tuple[str, str], dict[str, list[Fn]]] = defaultdict(lambda: defaultdict(list))
        self.objrefs: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)   # object member -> the name it refers to
        self.class_info: dict[tuple[str, str], dict] = {}
        self.classes: dict[str, list[str]] = defaultdict(list)             # class name -> files
        self.ifaces: set[str] = set()
        self.subtypes: dict[str, list[tuple[str, str]]] = defaultdict(list)
        self.modvars: dict[tuple[str, str], str] = {}                       # (file, name) -> class of `const x = new X()`
        self.children: dict[int, dict[str, Fn]] = {}
        self.fn_class: dict[int, tuple[str, str]] = {}                      # method fn id -> (file, class)
        self.returns: dict[int, str] = {}                                   # fn id -> class it returns
        # routers declared at module level: (file, variable) -> mounts, and the entries each one declares
        self.mounts: dict[tuple[str, str], list[tuple[tuple[str, str], str]]] = defaultdict(list)
        self.pending_mounts: list[tuple[tuple[str, str], str, str, tuple[str, str], Fn]] = []
        self.entry_owner: list[tuple[Entry, tuple[str, str], str]] = []
        self.pending_exports: list[tuple[str, str, int, str | None, str, str]] = []
        self.pkg_programs: dict[str, str] | None = None
        # functions that hand one of their own parameters to a registration call (`register(queue, processor)`
        # wrapping `new Worker(queue, processor)`), and the calls that may be calls to one
        self.wrapper_like = re.compile(rules.get("registration_like", r"\b\B"))
        self.reg_wrappers: dict[int, list[tuple[str, tuple[int, ...], int, str]]] = defaultdict(list)
        self.wrapper_names: dict[str, list[Fn]] = defaultdict(list)
        self.argcalls: dict[str, list[tuple]] = defaultdict(list)
        # Effect service tag name -> [(file, is test, {method name: [Fn]})]: the layers that implement it
        self.layers: dict[str, list[tuple[str, bool, dict[str, list[Fn]]]]] = defaultdict(list)

    # ---- per file ---------------------------------------------------------------------
    def prescan(self, rel, src):
        if self.resolver is None:
            self.resolver = Resolver(self.ix.root, [f for f in self.ix.files_seen if f.endswith(EXTS)])
            self._package_programs()
        names = set()
        for rx in FN_NAME_RES:
            names.update(rx.findall(src))
        self.fn_names.update(n.decode() for n in names if n not in NOT_FN_NAMES_B)

    def _package_programs(self) -> None:
        """Files that a package.json `bin` or `scripts` entry runs: programs, whatever they look like."""
        self.pkg_programs = {}
        res = self.resolver
        for d in sorted(res.dirs):
            pkg = res.package_json(d)
            if pkg is None:
                continue
            cmds: list[tuple[str, str]] = []
            b = pkg.get("bin")
            for name, path in (b.items() if isinstance(b, dict) else [(pkg.get("name", ""), b)] if isinstance(b, str) else []):
                if isinstance(path, str):
                    cmds.append((str(name), path))
            scripts = pkg.get("scripts")
            for name, cmd in (scripts.items() if isinstance(scripts, dict) else []):
                if isinstance(cmd, str):
                    for m in re.finditer(r"(?:^|\s)(?:node|tsx|ts-node|bun(?:\s+run)?|ts-node-dev|nodemon|esno|deno\s+run)\s+(?:-\S+\s+)*([\w./@-]+\.[cm]?[jt]s)\b", cmd):
                        cmds.append((f"{name}", m.group(1)))
            for name, path in cmds:
                for variant in res._source_variants(path.lstrip("./")):
                    hit = res.as_file((d + "/" if d else "") + variant)
                    if hit is not None:
                        self.pkg_programs.setdefault(hit, name)
                        break

    def parse(self, rel, src):
        if len(src) > 20_000 and len(src) / (src.count(b"\n") + 1) > 1000:
            return                                          # a bundle: no call graph worth having
        lang = language_for(rel)
        self._src, self._file_text = src, {}
        tree = self.parsers[id(lang)].parse(src)
        if origins.TREE_HOOK is not None:
            origins.TREE_HOOK(self.name, lang, rel, src, tree)
        caps = QueryCursor(self.queries[id(lang)]).captures(tree.root_node)
        is_test = is_ts_test(rel)
        mod = self.add_fn(Fn(rel, self.name, "<module>", "", "", (0, len(src) + 1, 1, src.count(b"\n") + 2), module=True,
                             test=is_test))
        self.modfn[rel] = mod
        imports = self.imports.setdefault(rel, {})
        resolve = self.resolver.resolve
        for node in caps.get("imp", []):
            source = node.child_by_field_name("source")
            if source is None:
                continue
            target = resolve(rel, decode_string(source))
            for c in node.named_children:
                if c.type != "import_clause":
                    continue
                for part in c.named_children:
                    if part.type == "identifier":
                        imports[_t(part)] = (target, "default")
                    elif part.type == "namespace_import":
                        ident = next((x for x in part.named_children if x.type == "identifier"), None)
                        if ident is not None:
                            imports[_t(ident)] = (target, "*")
                    elif part.type == "named_imports":
                        for spec in part.named_children:
                            if spec.type == "import_specifier":
                                nm, alias = spec.child_by_field_name("name"), spec.child_by_field_name("alias")
                                if nm is not None:
                                    imports[_t(alias or nm)] = (target, _t(nm))
        # classes and interfaces
        class_at: dict[int, str] = {}
        class_decs: dict[int, list[Node]] = {}
        for node in caps.get("iface", []):
            self.ifaces.add(_t(node.child_by_field_name("name")))
        for node in caps.get("class", []):
            name = _t(node.child_by_field_name("name"))
            if not name:
                p = node.parent
                name = _t(p.child_by_field_name("name")) if p is not None and p.type == "variable_declarator" else ""
            if not name:
                continue
            class_at[node.id] = name
            info = self.class_info.setdefault((rel, name), {"extends": "", "implements": [], "fields": {}})
            self.classes[name].append(rel)
            decs = [c for c in node.children if c.type == "decorator"]
            if node.parent is not None and node.parent.type == "export_statement":
                decs += [c for c in node.parent.children if c.type == "decorator"]
            class_decs[node.id] = decs
            for c in node.children:
                if c.type == "class_heritage":
                    for h in c.named_children:
                        if h.type == "extends_clause":
                            base = _ts_type(_t(h.child_by_field_name("value") or (h.named_children[0] if h.named_children else None)))
                            if base:
                                info["extends"] = base
                                self.subtypes[base].append((rel, name))
                        elif h.type == "implements_clause":
                            for tnode in h.named_children:
                                base = _ts_type(_t(tnode))
                                if base:
                                    info["implements"].append(base)
                                    self.subtypes[base].append((rel, name))
                        elif h.type in ("identifier", "member_expression"):     # JavaScript: class A extends B
                            base = _ts_type(_t(h))
                            if base:
                                info["extends"] = base
                                self.subtypes[base].append((rel, name))
            body = node.child_by_field_name("body")
            for member in (body.named_children if body is not None else ()):
                if member.type == "public_field_definition":
                    fname = _t(member.child_by_field_name("name"))
                    typ = member.child_by_field_name("type")
                    value = _unwrap(member.child_by_field_name("value"))
                    tt = _ts_type(_t(typ)) if typ is not None else ""
                    if not tt and value is not None and value.type == "new_expression":
                        tt = _ts_type(_t(value.child_by_field_name("constructor")))
                    if fname and tt:
                        info["fields"][fname] = tt

        # functions
        node_fn: dict[int, Fn] = {}
        func_nodes = sorted(caps.get("func", []) + caps.get("afunc", []), key=lambda n: n.start_byte)
        for node in func_nodes:
            name = func_name(node)
            if not name:
                p = node.parent
                if p is not None and p.type == "export_statement" and any(c.type == "default" for c in p.children):
                    name = "default"
                else:
                    continue
            if name.startswith(("'", '"', "`", "[")):
                name = name.strip("'\"`[]")
            container, cls_key = "", None
            holder = node.parent
            while holder is not None and holder.type in UNWRAP_TYPES:
                holder = holder.parent
            if node.type == "method_definition" or (holder is not None and holder.type == "public_field_definition"):
                body = node.parent if node.type == "method_definition" else holder.parent
                owner = body.parent if body is not None else None
                if owner is not None and owner.id in class_at:
                    container = class_at[owner.id]
                    cls_key = (rel, container)
                elif body is not None and body.type == "object":
                    container = self._object_name(body)
            elif holder is not None and holder.type == "pair":
                container = self._object_name(holder.parent) if holder.parent is not None else ""
            params = params_of(node)
            fn = self.add_fn(Fn(rel, self.name, name, f"{container}.{name}" if container else name, container, node,
                                method=bool(container), nparams=len(params), test=is_test))
            fn.extra = {"$params": [_t(p) if p.type == "identifier" else "" for p in params]}
            node_fn[node.id] = fn
            rt = node.child_by_field_name("return_type")
            body = node.child_by_field_name("body")
            ret = _ts_type(_t(rt)) if rt is not None else ""
            if not ret and body is not None:
                made = _unwrap(body) if body.type != "statement_block" else None
                if made is not None and made.type == "new_expression":
                    ret = _ts_type(_t(made.child_by_field_name("constructor")))
                elif made is None and b"return new " in body.text:
                    m = RETURN_NEW.search(body.text)
                    ret = _ts_type(m.group(1).decode()) if m else ""
            if ret:
                self.returns[fn.id] = ret
            if container:
                self.members[(rel, container)][name].append(fn)
                if cls_key is not None:
                    self.fn_class[fn.id] = cls_key
                    if name == "constructor":       # constructor(private readonly users: UserService)
                        prm = node.child_by_field_name("parameters")
                        for p in (prm.named_children if prm is not None else ()):
                            if p.type in ("required_parameter", "optional_parameter"):
                                pat, typ = p.child_by_field_name("pattern"), p.child_by_field_name("type")
                                tt = _ts_type(_t(typ)) if typ is not None else ""
                                if pat is not None and pat.type == "identifier" and tt:
                                    self.class_info[cls_key]["fields"].setdefault(_t(pat), tt)
        # a name bound to a wrapped function is a function too: `export const getUser = cache(async (id) => ...)`,
        # `check = withReporting(this._check.bind(this))`
        local_names = {f.name for f in node_fn.values()}
        for node in caps.get("callvar", []) + caps.get("callfield", []):
            value = node.child_by_field_name("value")
            nm = node.child_by_field_name("name")
            if value is None or value.type != "call_expression" or nm is None or nm.id in node_fn:
                continue
            is_field = node.type == "public_field_definition"
            if not is_field and (nm.type != "identifier" or node.parent is None or node.parent.parent is None or
                                 node.parent.parent.type not in ("program", "export_statement")):
                continue
            if not self._wraps_function(value, local_names, 0):
                continue
            container = ""
            if is_field:
                owner = node.parent.parent if node.parent is not None else None
                container = class_at.get(owner.id, "") if owner is not None else ""
                if not container:
                    continue
            name = _t(nm)
            fn = self.add_fn(Fn(rel, self.name, name, f"{container}.{name}" if container else name, container, value,
                                method=bool(container), test=is_test))
            fn.extra = {}
            node_fn[value.id] = fn
            if container:
                self.members[(rel, container)][name].append(fn)
                self.fn_class[fn.id] = (rel, container)
        # a member of an object written as a wrapped function: `export const repo = { count: withSpan("count", async (id) => ...) }`
        for node in caps.get("callpair", []):
            value, key = node.child_by_field_name("value"), node.child_by_field_name("key")
            if value is None or key is None or value.id in node_fn or not self._wraps_function(value, local_names, 0):
                continue
            callee = _unwrap(value.child_by_field_name("function"))
            last = _t(callee.child_by_field_name("property")) if callee is not None and callee.type == "member_expression" else _t(callee)
            if last in self.reg_names or last in self.mount_names or last in self.factory_names:
                continue        # a registration (`list: procedure.query(fn)`): the entry-point rules read it
            name = _t(key).strip("'\"`")
            if not re.fullmatch(r"[A-Za-z_$][\w$]*", name):
                continue
            container = self._object_name(node.parent) if node.parent is not None else ""
            fn = self.add_fn(Fn(rel, self.name, name, f"{container}.{name}" if container else name, container, value,
                                method=bool(container), test=is_test))
            fn.extra = {}
            node_fn[value.id] = fn
            if container:
                self.members[(rel, container)][name].append(fn)
        self._effect_layers(rel, caps.get("call", []), node_fn, is_test)
        self.link(rel, src)
        for fn in self.ix.by_file[rel]:
            if fn.lex is mod and not fn.container:
                self.top[rel].setdefault(fn.name, fn)
        # exports
        exports = self.exports[rel]
        for node in caps.get("exp", []):
            self._export_statement(rel, node, exports, node_fn)
        for node in caps.get("massign", []):                # module.exports = ..., exports.x = ...
            left = _t(node.child_by_field_name("left"))
            right = _unwrap(node.child_by_field_name("right"))
            if right is None or not left.startswith(("module.exports", "exports.")):
                continue
            key = left.removeprefix("module.exports").removeprefix("exports").lstrip(".") or "default"
            if "." in key:
                continue
            if right.type == "identifier":
                exports.setdefault(key, _t(right))
            elif right.id in node_fn:
                exports.setdefault(key, node_fn[right.id].name)
                self.top[rel].setdefault(node_fn[right.id].name, node_fn[right.id])
            elif right.type == "object" and key != "default":       # exports.repo = { find() {} }
                exports.setdefault(key, key)
            elif right.type == "object":
                for k, v in object_pairs(right).items():
                    v = _unwrap(v)
                    if v is not None and v.type in ("identifier", "shorthand_property_identifier"):
                        exports.setdefault(k, _t(v))
                    elif v is not None and v.id in node_fn:
                        exports.setdefault(k, node_fn[v.id].name)
                        self.top[rel].setdefault(node_fn[v.id].name, node_fn[v.id])

        # entry points: registration calls, constructors, decorators, file conventions
        at = self.ix.at_byte
        added = False
        reg_args: set[int] = set()
        calls = caps.get("call", [])
        for node in calls:
            f = _unwrap(node.child_by_field_name("function"))
            if f is None:
                continue
            if f.type == "member_expression":
                last = _t(f.child_by_field_name("property"))
            elif f.type == "identifier":
                last = _t(f)
            elif f.type == "import":
                self._dynamic_import(rel, node, at)
                continue
            elif f.type == "call_expression":          # createFileRoute("/x")({ loader }): a curried registration
                inner = _unwrap(f.child_by_field_name("function"))
                if inner is not None and inner.type == "identifier" and _t(inner) in self.reg_names:
                    added |= self._registration(rel, node, f, _t(inner), at, node_fn, reg_args, is_test)
                continue
            else:
                continue
            if last == "require":
                self._require(rel, node, imports)
            if last in self.factory_names:                  # createTRPCRouter({ traces: traceRouter })
                parent = (rel, self._binding_name(node) or ("default" if self._is_default_export(node) else ""))
                for a in call_args(node):
                    a = _unwrap(a)
                    for k, v in (object_pairs(a).items() if a is not None and a.type == "object" else ()):
                        v = _unwrap(v)
                        if v is not None and v.type in ("identifier", "shorthand_property_identifier"):
                            self.pending_mounts.append((parent, k, rel, ("", _t(v)), mod))
            if last in self.reg_names or last in self.mount_names:
                added |= self._registration(rel, node, f, last, at, node_fn, reg_args, is_test)
            if self.wrapper_like.match(last):
                added |= self._arg_call(rel, node, f, last, at, node_fn)
        for node in caps.get("new", []):
            ctor = node.child_by_field_name("constructor")
            if ctor is not None and _t(ctor).split(".")[-1] in self.new_names:
                added |= self._new(rel, node, ctor, at, node_fn, reg_args)
        for node in caps.get("class", []):
            if node.id in class_at:
                self._class_entries(rel, node, class_at[node.id], class_decs.get(node.id, []), node_fn)
        added |= self._file_entries(rel, src, tree.root_node, exports, node_fn, mod, is_test)
        if added:
            self.link(rel, src)

        # variable types: typed parameters and `const x = new X()`
        for node in caps.get("param", []):
            pat, typ = node.child_by_field_name("pattern"), node.child_by_field_name("type")
            if pat is None or typ is None or pat.type != "identifier":
                continue
            tt = _ts_type(_t(typ))
            owner = at(rel, node.start_byte)
            if tt and owner is not None:
                self._extra(owner)[_t(pat)] = tt
        for node in caps.get("newvar", []):
            nm = node.child_by_field_name("name")
            value = node.child_by_field_name("value")
            if nm is None or nm.type != "identifier" or value is None:
                continue
            tt = _ts_type(_t(value.child_by_field_name("constructor")))
            owner = at(rel, node.start_byte)
            if not tt or owner is None:
                continue
            if owner.module:
                self.modvars[(rel, _t(nm))] = tt
            else:
                self._extra(owner)[_t(nm)] = tt
        for node in caps.get("yieldvar", []):               # const repo = yield* SomeRepository (an Effect service)
            nm, value = node.child_by_field_name("name"), node.child_by_field_name("value")
            inner = value.named_children[-1] if value is not None and value.named_children else None
            if inner is None or inner.type != "identifier" or b"*" not in value.text[:7]:
                continue
            owner = at(rel, node.start_byte)
            if owner is not None and not owner.module:
                self._extra(owner).setdefault(_t(nm), "tag:" + _t(inner))
        for node in caps.get("destruct", []):               # const { rawQuery, parseFilters } = clickhouse
            pattern, value = node.child_by_field_name("name"), node.child_by_field_name("value")
            owner = at(rel, node.start_byte)
            if owner is None or value is None or value.end_byte - value.start_byte > 60:
                continue
            source = re.sub(r"\s+", "", _t(value))
            table = self._extra(owner).setdefault("$alias", {})
            for c in pattern.named_children:
                if c.type == "shorthand_property_identifier_pattern":
                    table[_t(c)] = (source, _t(c))
                elif c.type == "pair_pattern":
                    v = c.child_by_field_name("value")
                    if v is not None and v.type == "identifier":
                        table[_t(v)] = (source, _t(c.child_by_field_name("key")))
        for node in caps.get("callvar", []):                # const repo = container.get<Repo>(TOKEN), const svc = getService()
            nm = node.child_by_field_name("name")
            call = _unwrap(node.child_by_field_name("value"))
            if nm is None or nm.type != "identifier" or call is None or call.type != "call_expression" or call.id in node_fn:
                continue
            targs = call.child_by_field_name("type_arguments")
            tt = _ts_type(_t(targs.named_children[0])) if targs is not None and targs.named_children else ""
            if not tt:
                cf = _unwrap(call.child_by_field_name("function"))
                if cf is None or cf.type not in ("identifier", "member_expression") or cf.end_byte - cf.start_byte > 60:
                    continue
                tt = "call:" + re.sub(r"\s+", "", _t(cf))
            owner = at(rel, node.start_byte)
            if owner is None:
                continue
            if owner.module:
                self.modvars.setdefault((rel, _t(nm)), tt)
            else:
                self._extra(owner).setdefault(_t(nm), tt)

        # references and calls
        names = self.fn_names
        for node in caps.get("ref", []):
            if node.id in reg_args:
                continue
            if node.type == "member_expression":
                name = _t(node.child_by_field_name("property"))
                if name not in names:
                    continue
                obj = node.child_by_field_name("object")
                if obj is None or obj.end_byte - obj.start_byte > 80:
                    continue
                qual = _t(obj)
            else:
                name = _t(node)
                if name not in names and name not in imports:
                    continue
                qual = ""
                # `export const repo = { find, save: saveImpl }`: repo.save is saveImpl
                holder = node.parent if node.type == "shorthand_property_identifier" else \
                    node.parent.parent if node.parent is not None and node.parent.type == "pair" else None
                if holder is not None and holder.type == "object":
                    obj_name = self._object_name(holder)
                    if obj_name:
                        key = name if node.type == "shorthand_property_identifier" else \
                            _t(node.parent.child_by_field_name("key")).strip("'\"`")
                        self.objrefs[(rel, obj_name)].setdefault(key, name)
            owner = at(rel, node.start_byte)
            if owner is not None:
                owner.calls.append(("r", name, qual, node.start_point[0] + 1, -1))
        for node in calls:
            f = _unwrap(node.child_by_field_name("function"))
            if f is None:
                continue
            if f.type == "identifier":
                name, qual = _t(f), ""
                if name not in names and name not in imports:
                    continue
            elif f.type == "member_expression":
                name = _t(f.child_by_field_name("property"))
                obj = f.child_by_field_name("object")
                if name in ("bind", "call", "apply"):       # this._impl.bind(this), handler.call(this, req)
                    inner = _unwrap(obj)
                    if inner is not None and inner.type == "member_expression":
                        name, obj = _t(inner.child_by_field_name("property")), inner.child_by_field_name("object")
                    elif inner is not None and inner.type == "identifier":
                        name, obj = _t(inner), None
                if name not in names:
                    continue
                qual = self._qual(obj) if obj is not None else ""
            else:
                continue
            owner = at(rel, node.start_byte)
            if owner is None:
                continue
            args = node.child_by_field_name("arguments")
            owner.calls.append(("c", name, qual, node.start_point[0] + 1, args.named_child_count if args is not None else -1))
        for node in caps.get("new", []):                    # new Foo(...) runs Foo's constructor
            ctor = node.child_by_field_name("constructor")
            if ctor is not None and ctor.type == "identifier" and (_t(ctor) in self.classes or _t(ctor) in imports):
                owner = at(rel, node.start_byte)
                if owner is not None:
                    owner.calls.append(("c", "constructor", "new:" + _t(ctor), node.start_point[0] + 1, -1))
        if _directive(src) == b"use client":
            self.client_files.add(rel)
            return
        for node in caps.get("jsx", []):                    # <Stats /> renders Stats; -2 marks the edge as a render
            name = _t(node)
            if name[:1].isupper() and (name in names or name in imports):
                owner = at(rel, node.start_byte)
                if owner is not None:
                    owner.calls.append(("c", name, "", node.start_point[0] + 1, -2))

    # ---- Effect layers ----------------------------------------------------------------
    def _effect_layers(self, rel: str, calls: list[Node], node_fn: dict[int, Fn], is_test: bool) -> None:
        """`Layer.effect(Tag, ...)` / `Layer.succeed(Tag, {...})`: the functions of the object the layer builds, by key,
        recorded as the implementation of the service `Tag`. A member written as a wrapped function
        (`save: Effect.fn("x")(function* (...) {...})`) becomes a function of its own, named by its key."""
        for node in calls:
            f = _unwrap(node.child_by_field_name("function"))
            if f is None or f.type != "member_expression" or _t(f.child_by_field_name("object")) != "Layer" \
                    or _t(f.child_by_field_name("property")) not in EFFECT_LAYER_CALLS:
                continue
            args = [_unwrap(a) for a in call_args(node)]
            if len(args) < 2 or args[0] is None or args[1] is None or args[0].type not in ("identifier", "member_expression"):
                continue
            methods: dict[str, list[Fn]] = defaultdict(list)
            for obj in self._layer_objects(args[1], 0):
                for key, v in object_pairs(obj).items():
                    got = self._layer_member(rel, key, _unwrap(v), node_fn, args[1], is_test)
                    if got is not None:
                        methods[key].append(got)
            if methods:
                self.layers[_t(args[0]).split(".")[-1]].append((rel, is_test, dict(methods)))

    def _layer_objects(self, impl: Node | None, depth: int) -> list[Node]:
        """The object literals a layer's implementation builds: the object itself, `Tag.of({...})`, or what the
        generator or function given to `Effect.gen(...)` returns."""
        impl = _unwrap(impl)
        if impl is None or depth > 3:
            return []
        if impl.type == "object":
            return [impl]
        if impl.type == "call_expression":
            out = []
            for a in call_args(impl):
                out += self._layer_objects(a, depth + 1)
            return out
        if impl.type in INLINE_FUNCS or impl.type == "generator_function":
            body = impl.child_by_field_name("body")
            if body is None:
                return []
            if body.type != "statement_block":
                return self._layer_objects(body, depth + 1)
            out = []
            todo = list(body.named_children)
            while todo:
                st = todo.pop()
                if st.type == "return_statement":
                    for v in st.named_children:
                        out += self._layer_objects(v, depth + 1)
                elif st.type in ("if_statement", "statement_block", "else_clause", "try_statement"):
                    todo.extend(st.named_children)
            return out
        return []

    def _layer_member(self, rel: str, key: str, v: Node | None, node_fn: dict[int, Fn], scope: Node, is_test: bool) -> Fn | None:
        if v is None:
            return None
        if v.id in node_fn:
            return node_fn[v.id]
        if v.type in ("identifier", "shorthand_property_identifier"):
            name = _t(v)
            near = [f for f in node_fn.values() if f.name == name and scope.start_byte <= f.sb < scope.end_byte]
            return near[0] if near else next((f for f in node_fn.values() if f.name == name and not f.container), None)
        if v.type == "call_expression" and any(_unwrap(a) is not None and (_unwrap(a).type in INLINE_FUNCS or _unwrap(a).type == "generator_function")
                                               for a in call_args(v)):
            fn = self.add_fn(Fn(rel, self.name, key, key, "", v, test=is_test))
            fn.extra = {}
            node_fn[v.id] = fn
            return fn
        return None

    def _layer_method(self, fn: Fn, tag: str, name: str) -> list[Fn]:
        """`name` on the Effect service `tag`: the layers' members of that name (test layers only for test code)."""
        impls = self.layers.get(tag) or []
        if not fn.test:
            impls = [i for i in impls if not i[1]]
        found: list[Fn] = []
        for _, _, methods in impls:
            found += [f for f in methods.get(name, []) if f not in found]
        if len(found) > 1:
            self.ix.fanout[(fn.id, name)] = len(found)      # several layers provide it: each edge is a guess
        return found

    def _wraps_function(self, call: Node, local_names: set[str], depth: int) -> bool:
        """Does a call take a function: `cache(async () => ...)`, `withAuth(handler)`, `wrap(this._impl.bind(this))`?"""
        f = _unwrap(call.child_by_field_name("function"))
        if f is None or depth > 2:
            return False
        if f.type == "call_expression":      # a curried wrapper: `Effect.fn("name")(function* () {...})`
            f = _unwrap(f.child_by_field_name("function"))
            if f is None:
                return False
        last = _t(f.child_by_field_name("property")) if f.type == "member_expression" else _t(f) if f.type == "identifier" else ""
        if not last or last in IMMEDIATE:
            return False
        for a in call_args(call):
            a = _unwrap(a)
            if a is None:
                continue
            if a.type in INLINE_FUNCS or (a.type == "identifier" and _t(a) in local_names):
                return True
            if a.type == "call_expression":
                af = _unwrap(a.child_by_field_name("function"))
                if af is not None and af.type == "member_expression" and _t(af.child_by_field_name("property")) == "bind":
                    return True
                if self._wraps_function(a, local_names, depth + 1):
                    return True
        return False

    @staticmethod
    def _extra(fn: Fn) -> dict:
        if fn.extra is None:
            fn.extra = {}
        return fn.extra

    @staticmethod
    def _qual(obj: Node | None) -> str:
        obj = _unwrap(obj)
        if obj is None:
            return "?"
        t = obj.type
        if t in ("this", "super", "identifier"):
            return _t(obj)
        if t == "member_expression" and obj.end_byte - obj.start_byte < 80:
            return re.sub(r"\s+|\?|!", "", _t(obj))
        if t == "new_expression":
            return "new:" + _t(obj.child_by_field_name("constructor")).split(".")[-1]
        if t == "call_expression":
            f = _unwrap(obj.child_by_field_name("function"))
            if f is not None and f.type == "import":
                return "?"
            return "call:" + re.sub(r"\s+", "", _t(f)) if f is not None and f.end_byte - f.start_byte < 80 else "?"
        return "?"

    @staticmethod
    def _object_name(obj: Node | None) -> str:
        """The name an object literal is bound to: `const repo = { ... }`, `export default { ... }`, `module.exports = { ... }`."""
        if obj is None or obj.type != "object":
            return ""
        p = obj.parent
        while p is not None and (p.type in UNWRAP_TYPES or p.type in ("arguments", "call_expression")):
            p = p.parent            # defineConfig({ ... }), router({ ... })
        if p is None:
            return ""
        if p.type == "variable_declarator":
            nm = p.child_by_field_name("name")
            return _t(nm) if nm is not None and nm.type == "identifier" else ""
        if p.type == "export_statement":
            return "default"
        if p.type == "assignment_expression":
            left = _t(p.child_by_field_name("left"))
            return "default" if left == "module.exports" else left.rpartition(".")[2]
        if p.type == "pair":
            return _t(p.child_by_field_name("key")).strip("'\"`")
        return ""

    def _export_statement(self, rel: str, node: Node, exports: dict[str, str], node_fn: dict[int, Fn]) -> None:
        source = node.child_by_field_name("source")
        is_default = any(c.type == "default" for c in node.children)
        if source is not None:
            target = self.resolver.resolve(rel, decode_string(source))
            if target is None:
                return
            clause = next((c for c in node.named_children if c.type == "export_clause"), None)
            if clause is None:
                if any(c.type == "namespace_export" for c in node.named_children):
                    return
                self.reexports[rel].append((None, target))          # export * from "./x"
            else:
                names = {}
                for spec in clause.named_children:
                    if spec.type == "export_specifier":
                        nm, alias = spec.child_by_field_name("name"), spec.child_by_field_name("alias")
                        if nm is not None:
                            names[_t(alias or nm)] = _t(nm)
                self.reexports[rel].append((names, target))
            return
        decl = node.child_by_field_name("declaration")
        if decl is not None:
            if decl.type in ("function_declaration", "generator_function_declaration"):
                name = _t(decl.child_by_field_name("name")) or "default"
                exports["default" if is_default else name] = name
            elif decl.type in CLASS_TYPES:
                name = _t(decl.child_by_field_name("name"))
                if name:
                    exports["default" if is_default else name] = name
            elif decl.type in ("lexical_declaration", "variable_declaration"):
                for d in decl.named_children:
                    if d.type == "variable_declarator":
                        nm = d.child_by_field_name("name")
                        if nm is not None and nm.type == "identifier":
                            exports[_t(nm)] = _t(nm)
            return
        if is_default:
            value = _unwrap(node.child_by_field_name("value"))
            if value is None:
                return
            if value.type == "identifier":
                exports["default"] = _t(value)
            elif value.id in node_fn:
                exports["default"] = node_fn[value.id].name
                self.top[rel].setdefault(node_fn[value.id].name, node_fn[value.id])
            elif value.type in CLASS_TYPES:
                exports["default"] = _t(value.child_by_field_name("name"))
            elif value.type == "object":
                exports["default"] = "default"
            elif value.type == "call_expression":             # export default withAuth(handler)
                for a in call_args(value):
                    a = _unwrap(a)
                    if a is not None and a.type == "identifier":
                        exports.setdefault("default", _t(a))
                    elif a is not None and a.id in node_fn:
                        exports.setdefault("default", node_fn[a.id].name)
                        self.top[rel].setdefault(node_fn[a.id].name, node_fn[a.id])
                exports.setdefault("default", "default")
            return
        clause = next((c for c in node.named_children if c.type == "export_clause"), None)
        if clause is not None:
            for spec in clause.named_children:
                if spec.type == "export_specifier":
                    nm, alias = spec.child_by_field_name("name"), spec.child_by_field_name("alias")
                    if nm is not None:
                        exports[_t(alias or nm)] = _t(nm)

    def _require(self, rel: str, call: Node, imports: dict) -> None:
        args = call_args(call)
        if len(args) != 1 or args[0].type != "string":
            return
        target = self.resolver.resolve(rel, decode_string(args[0]))
        decl = call.parent
        while decl is not None and decl.type in UNWRAP_TYPES:
            decl = decl.parent
        if decl is None or decl.type != "variable_declarator":
            return
        self._bind_import(decl.child_by_field_name("name"), target, imports, default="*")

    @staticmethod
    def _bind_import(name: Node | None, target: str | None, table: dict, default: str) -> None:
        if name is None:
            return
        if name.type == "identifier":
            table[_t(name)] = (target, default)
        elif name.type == "object_pattern":
            for c in name.named_children:
                if c.type == "shorthand_property_identifier_pattern":
                    table[_t(c)] = (target, _t(c))
                elif c.type == "pair_pattern":
                    v = c.child_by_field_name("value")
                    if v is not None and v.type == "identifier":
                        table[_t(v)] = (target, _t(c.child_by_field_name("key")))

    def _dynamic_import(self, rel: str, call: Node, at) -> None:
        """`const { handler } = await import("./x")` binds names inside the function that does it."""
        args = call_args(call)
        if len(args) != 1 or args[0].type not in ("string", "template_string"):
            return
        target = self.resolver.resolve(rel, decode_string(args[0]))
        if target is None:
            return
        owner = at(rel, call.start_byte)
        if owner is None:
            return
        p = call.parent
        while p is not None and p.type in UNWRAP_TYPES:
            p = p.parent
        table = self._extra(owner).setdefault("$imp", {})
        if p is not None and p.type == "variable_declarator":
            self._bind_import(p.child_by_field_name("name"), target, table, default="*")
        elif p is not None and p.type == "member_expression":         # (await import("./x")).default(...)
            owner.calls.append(("c", _t(p.child_by_field_name("property")), "import:" + target, call.start_point[0] + 1, -1))
        else:
            table.setdefault("$lazy", []).append(target)              # import("./x").then(...), lazy(() => import("./x"))

    # ---- entry points -----------------------------------------------------------------
    def _handler(self, rel: str, node: Node | None, owner: Fn | None, refs: list, targets: list, seen: set,
                 node_fn: dict[int, Fn], depth: int = 0) -> None:
        node = _unwrap(node)
        if node is None or depth > 6:
            return
        line = node.start_point[0] + 1
        t = node.type
        seen.add(node.id)
        if t in ("identifier", "shorthand_property_identifier"):
            refs.append(("r", _t(node), "", line, -1))
        elif t == "member_expression":
            obj = node.child_by_field_name("object")
            if obj is not None and obj.end_byte - obj.start_byte < 80:
                refs.append(("r", _t(node.child_by_field_name("property")), self._qual(obj), line, -1))
        elif t in INLINE_FUNCS:
            fn = node_fn.get(node.id)
            if fn is None:
                fn = self.add_fn(Fn(rel, self.name, "<fn>", owner.symbol if owner and not owner.module else "",
                                    owner.container if owner else "", node, inline=True, test=owner.test if owner else False))
                fn.extra = {}
                node_fn[node.id] = fn
            targets.append(fn)
        elif t == "call_expression":
            f = _unwrap(node.child_by_field_name("function"))
            if f is not None and f.type == "import":
                args = call_args(node)
                if len(args) == 1 and args[0].type == "string":
                    target = self.resolver.resolve(rel, decode_string(args[0]))
                    if target is not None:
                        refs.append(("r", "default", "import:" + target, line, -1))
                return
            if f is not None and f.type in ("identifier", "member_expression"):
                self._handler(rel, f, owner, refs, targets, seen, node_fn, depth + 1)
            for a in call_args(node):
                self._handler(rel, a, owner, refs, targets, seen, node_fn, depth + 1)
        elif t == "array":
            for a in node.named_children:
                self._handler(rel, a, owner, refs, targets, seen, node_fn, depth + 1)
        elif t == "object":
            for v in object_pairs(node).values():
                self._handler(rel, v, owner, refs, targets, seen, node_fn, depth + 1)
            for m in node.named_children:
                if m.type == "method_definition" and m.id in node_fn:
                    targets.append(node_fn[m.id])

    @staticmethod
    def _pos_kw(call: Node) -> tuple[list[Node], dict[str, Node]]:
        pos, kw = [], {}
        for a in call_args(call):
            u = _unwrap(a)
            if u is not None and u.type == "object":
                for k, v in object_pairs(u).items():
                    kw.setdefault(k, v)
                for m in u.named_children:
                    if m.type == "method_definition":
                        kw.setdefault(_t(m.child_by_field_name("name")), m)
            pos.append(u if u is not None else a)
        return pos, kw

    def _file_has(self, rel: str, pattern: str) -> bool:
        key = (rel, pattern)
        if key not in self._file_text:
            if len(self._file_text) > 64:
                self._file_text.clear()
            self._file_text[key] = bool(re.search(pattern.encode(), self._src))
        return self._file_text[key]

    def _registration(self, rel: str, node: Node, f: Node, last: str, at, node_fn: dict[int, Fn], reg_args: set[int],
                      is_test: bool) -> bool:
        chain = chain_text(f)
        owner = at(rel, node.start_byte)
        pos, kw = self._pos_kw(node)
        if f.type == "call_expression":             # curried: the first call's arguments come first
            ipos, ikw = self._pos_kw(f)
            pos, kw = ipos + pos, {**ikw, **kw}
        line = node.start_point[0] + 1
        if f.type == "member_expression" and _unwrap(f.child_by_field_name("object")).type == "call_expression":
            line = f.child_by_field_name("property").start_point[0] + 1     # a chain: each `.get(...)` has its own line
        root = _chain_root(f)
        key = (rel, root)
        if last in self.mount_names and pos:
            # app.use("/prefix", router), app.route("/prefix", sub), fastify.register(plugin, { prefix })
            prefix = ""
            first = pos[0]
            rest = pos
            if first.type in ("string", "template_string"):
                prefix = self.ix.consts.eval(self.name, rel, _t(first))[0]
                rest = pos[1:]
            elif "prefix" in kw:
                prefix = self.ix.consts.eval(self.name, rel, _t(kw["prefix"]))[0]
            for a in rest:
                a = _unwrap(a)
                if a is None:
                    continue
                if a.type == "identifier":
                    self.pending_mounts.append((key, prefix, rel, ("", _t(a)), owner))
                elif a.type == "call_expression":
                    cf = _unwrap(a.child_by_field_name("function"))
                    if cf is not None and cf.type == "identifier" and _t(cf) == "require" and call_args(a):
                        spec = call_args(a)[0]
                        target = self.resolver.resolve(rel, decode_string(spec)) if spec.type == "string" else None
                        if target is not None:
                            self.pending_mounts.append((key, prefix, rel, (target, "default"), owner))
                    elif cf is not None and cf.type in ("identifier", "member_expression") and owner is not None:
                        name = _t(cf) if cf.type == "identifier" else _t(cf.child_by_field_name("property"))
                        qual = "" if cf.type == "identifier" else self._qual(cf.child_by_field_name("object"))
                        self.ix.nests.append((owner, prefix, ("c", name, qual, line, -1)))
                if a.type == "identifier" and owner is not None:      # a plugin function: fastify.register(routes, { prefix })
                    self.ix.nests.append((owner, prefix, ("r", _t(a), "", line, -1)))
        added = False
        for rx, rule in self.call_rules:
            if last not in rule.get("names", ()):
                continue
            m = rx.search(chain)
            if not m:
                continue
            if rule.get("not_on") and re.search(rule["not_on"], chain):
                continue
            if rule.get("not_awaited") and _awaited(node):
                continue
            if rule.get("file_text") and not self._file_has(rel, rule["file_text"]):
                continue
            rpos, rkw = pos, kw
            path_from_chain = None
            if rule.get("route_object"):
                # app.openapi(createRoute({ method, path }), handler): method and path are the route object's
                rkw = self._route_object(node, pos[0] if pos else None, rule["route_object"])
                if rkw is None:
                    continue
                rpos = pos[1:]
            if rule["kind"] == "http" and rule.get("path", 0) == 0 and (not pos or pos[0].type not in ("string", "template_string",
                                                                                                    "identifier", "binary_expression", "member_expression")):
                # router.route("/x").get(handler)
                inner = _unwrap(f.child_by_field_name("object")) if f.type == "member_expression" else None
                while inner is not None and inner.type == "call_expression":
                    cf = _unwrap(inner.child_by_field_name("function"))
                    if cf is not None and cf.type == "member_expression" and _t(cf.child_by_field_name("property")) == "route":
                        a = call_args(inner)
                        if a and a[0].type in ("string", "template_string"):
                            path_from_chain = a[0]
                        break
                    inner = _unwrap(cf.child_by_field_name("object")) if cf is not None and cf.type == "member_expression" else None
                if path_from_chain is None:
                    continue
                rpos = [path_from_chain] + pos
            hit = apply_rule(self, rel, rule, m, rpos, rkw, chain_text=chain)
            if hit is None:
                continue
            if rule.get("route_object") and hit.path:
                hit.path = re.sub(r"\{(\w+)\}", r":\1", hit.path)       # OpenAPI `{id}` is the router's `:id`
                hit.name = re.sub(r"\{(\w+)\}", r":\1", hit.name)
            refs, targets, seen = [], [], set()
            for h in hit.handlers:
                self._handler(rel, h, owner, refs, targets, seen, node_fn)
            if rule.get("exports_of_kwargs"):
                for k in rule["exports_of_kwargs"]:
                    if k in kw:
                        self._exports_of(rel, kw[k], rule["kind"], line, owner)
                continue
            if not refs and not targets:
                continue
            self._note_wrapper(owner, hit.kind, refs, rpos, rule.get("path", 0) if hit.kind == "http" else rule.get("name"),
                               hit.method)
            name = hit.name
            if rule.get("name_from") == "key":
                name = self._binding_name(node)
            if not name and hit.kind != "http" and not refs and all(t.inline and not t.symbol for t in targets):
                name = f"{rel}:{line}"          # an anonymous handler at module level: named by where it is
            if hit.kind == "http" and rule.get("method") and hit.path is None:
                name = f"{rule['method']} {name}" if name else ""
            e = Entry(hit.kind, name, rel, line, targets=targets, pending=[(owner, r) for r in refs] if owner is not None else [],
                      decl=owner if owner is not None and not owner.module else None, path=hit.path, method=hit.method)
            if rule.get("tag"):
                e.tag = rule["tag"]
            self.ix.entries.append(e)
            reg_args.update(seen)
            added |= bool(targets)
            if hit.kind == "http" and (owner is None or owner.module) and root:
                sep = rule.get("join", "/")
                self.entry_owner.append((e, self._router_key(node, key, sep), sep))
            break
        return added

    def _route_object(self, call: Node, arg: Node | None, makers: list[str]) -> dict[str, Node] | None:
        """The options of a route object: `createRoute({...})` inline, or a module-level constant bound to one."""
        arg = _unwrap(arg)
        if arg is not None and arg.type == "identifier":
            root = call
            while root.parent is not None:
                root = root.parent
            arg = _unwrap(self._top_declarator(root, _t(arg)))
        if arg is None or arg.type != "call_expression":
            return None
        f = _unwrap(arg.child_by_field_name("function"))
        if f is None or _t(f).rsplit(".", 1)[-1] not in makers:
            return None
        return self._pos_kw(arg)[1]

    @staticmethod
    def _param_owner(owner: Fn | None, name: str) -> tuple[Fn, int] | None:
        """The enclosing function that has `name` as a parameter, and its index."""
        f = owner
        while f is not None and not f.module:
            params = f.extra.get("$params") if isinstance(f.extra, dict) else None
            if params and name in params:
                return f, params.index(name)
            f = f.lex
        return None

    def _note_wrapper(self, owner: Fn | None, kind: str, refs: list, pos: list[Node], name_index, method: str) -> None:
        """A registration whose handler is a parameter of the enclosing function makes that function a registration too."""
        by_fn: dict[int, tuple[Fn, set[int]]] = {}
        for r in refs:
            hit = self._param_owner(owner, r[1]) if not r[2] else None
            if hit is not None:
                by_fn.setdefault(hit[0].id, (hit[0], set()))[1].add(hit[1])
        for fn, indexes in by_fn.values():
            name_at = -1
            if isinstance(name_index, int) and 0 <= name_index < len(pos) and pos[name_index].type == "identifier":
                params = fn.extra.get("$params") or []
                text = _t(pos[name_index])
                name_at = params.index(text) if text in params else -1
            spec = (kind, tuple(sorted(indexes - {name_at})), name_at, method)
            if spec[1] and spec not in self.reg_wrappers[fn.id]:
                self.reg_wrappers[fn.id].append(spec)
                if fn not in self.wrapper_names[fn.name]:
                    self.wrapper_names[fn.name].append(fn)

    def _arg_call(self, rel: str, node: Node, f: Node, last: str, at, node_fn: dict[int, Fn]) -> bool:
        """Remember a call that passes a function, in case its callee turns out to be a registration wrapper."""
        args = call_args(node)
        if not args or len(args) > 6:
            return False
        owner = at(rel, node.start_byte)
        if owner is None:
            return False
        line = node.start_point[0] + 1
        info: list = []
        useful = added = False
        for a in args:
            u = _unwrap(a)
            if u is None:
                info.append(None)
            elif u.type == "identifier":
                info.append(("r", _t(u), "", line, -1))
                useful = True
            elif u.type == "member_expression" and u.end_byte - u.start_byte < 80:
                info.append(("r", _t(u.child_by_field_name("property")), self._qual(u.child_by_field_name("object")), line, -1))
            elif u.type in INLINE_FUNCS:
                fn = node_fn.get(u.id)
                if fn is None:
                    fn = self.add_fn(Fn(rel, self.name, "<fn>", owner.symbol if not owner.module else "", owner.container, u,
                                        inline=True, test=owner.test))
                    fn.extra = {}
                    node_fn[u.id] = fn
                    added = True
                info.append(fn)
                useful = True
            else:
                info.append(None)
        if useful:
            qual = self._qual(f.child_by_field_name("object")) if f.type == "member_expression" else ""
            texts = [_t(a)[:80] if a.end_byte - a.start_byte < 200 else "" for a in args]
            self.argcalls[last].append((owner, rel, line, qual, info, texts))
        return added

    def _wrapper_entries(self) -> None:
        done: set[tuple] = set()
        for _ in range(4):
            fresh = False
            for wname, fns in list(self.wrapper_names.items()):
                for call in self.argcalls.get(wname, ()):
                    owner, rel, line, qual, info, texts = call
                    try:
                        resolved = self.resolve(owner, ("c", wname, qual, line, -1))
                    except Exception:
                        resolved = []
                    for wfn in fns:
                        if wfn not in resolved:
                            continue
                        for spec in self.reg_wrappers[wfn.id]:
                            key = (id(call), wfn.id, spec)
                            if key in done:
                                continue
                            done.add(key)
                            kind, indexes, name_at, method = spec
                            targets, pending = [], []
                            for i in indexes:
                                a = info[i] if i < len(info) else None
                                if isinstance(a, Fn):
                                    targets.append(a)
                                elif a is not None:
                                    pending.append((owner, a))
                                    up = self._param_owner(owner, a[1]) if not a[2] else None
                                    if up is not None:      # a wrapper around the wrapper
                                        up_name = -1
                                        if 0 <= name_at < len(info) and info[name_at] is not None and not isinstance(info[name_at], Fn):
                                            hit = self._param_owner(owner, info[name_at][1])
                                            up_name = hit[1] if hit is not None and hit[0] is up[0] else -1
                                        up_spec = (kind, (up[1],), up_name, method)
                                        if up_spec not in self.reg_wrappers[up[0].id]:
                                            self.reg_wrappers[up[0].id].append(up_spec)
                                            if up[0] not in self.wrapper_names[up[0].name]:
                                                self.wrapper_names[up[0].name].append(up[0])
                                            fresh = True
                            if not targets and not pending:
                                continue
                            text = texts[name_at].strip() if 0 <= name_at < len(texts) else ""
                            name = text[1:-1] if len(text) > 1 and text[0] in "'\"`" and text[-1] == text[0] else text
                            if kind == "http":
                                name = _http_name(method, name) if name else ""
                            self.ix.entries.append(Entry(kind, name, rel, line, targets=targets, pending=pending))
            if not fresh:
                break

    def _router_key(self, node: Node, key: tuple[str, str], sep: str) -> tuple[str, str]:
        """For a tRPC procedure: the router object it sits in (`export const userRouter = router({ ... })`)."""
        if sep != ".":
            return key
        p = node.parent
        while p is not None and p.type != "program":
            if p.type == "variable_declarator":
                return (key[0], _t(p.child_by_field_name("name")))
            if p.type == "export_statement" and any(c.type == "default" for c in p.children):
                return (key[0], "default")
            p = p.parent
        return (key[0], "")

    @staticmethod
    def _is_default_export(node: Node) -> bool:
        p = node.parent
        while p is not None and p.type in UNWRAP_TYPES:
            p = p.parent
        return p is not None and p.type == "export_statement" and any(c.type == "default" for c in p.children)

    @staticmethod
    def _binding_name(node: Node) -> str:
        """`list: procedure.query(...)` -> list; `export const list = procedure.query(...)` -> list."""
        p = node.parent
        while p is not None and (p.type in UNWRAP_TYPES or p.type in ("member_expression", "call_expression", "arguments")):
            p = p.parent
        if p is not None and p.type == "pair":
            return _t(p.child_by_field_name("key")).strip("'\"`")
        if p is not None and p.type == "variable_declarator":
            return _t(p.child_by_field_name("name"))
        return ""

    def _new(self, rel: str, node: Node, ctor: Node, at, node_fn: dict[int, Fn], reg_args: set[int]) -> bool:
        text = _t(ctor)
        owner = at(rel, node.start_byte)
        pos, kw = self._pos_kw(node)
        for rx, rule in self.new_rules:
            m = rx.search(text)
            if not m:
                continue
            hit = apply_rule(self, rel, rule, m, pos, kw, chain_text=text)
            if hit is None:
                continue
            refs, targets, seen = [], [], set()
            for h in hit.handlers:
                self._handler(rel, h, owner, refs, targets, seen, node_fn)
            if not refs and not targets:
                continue
            self._note_wrapper(owner, hit.kind, refs, pos, rule.get("name"), "")
            e = Entry(hit.kind, hit.name, rel, node.start_point[0] + 1, targets=targets,
                      pending=[(owner, r) for r in refs] if owner is not None else [])
            self.ix.entries.append(e)
            reg_args.update(seen)
            return bool(targets)
        return False

    def _exports_of(self, rel: str, node: Node, kind: str, line: int, owner: Fn | None) -> None:
        """Temporal: `Worker.create({ activities, workflowsPath: require.resolve("./workflows") })`."""
        node = _unwrap(node)
        if node is None:
            return
        target, local = None, ""
        if node.type in ("identifier", "shorthand_property_identifier"):
            imp = self.imports.get(rel, {}).get(_t(node))
            if imp is not None and imp[0] is not None:
                target, local = imp[0], imp[1]
        elif node.type == "call_expression":
            args = call_args(node)
            if args and args[0].type == "string":
                target, local = self.resolver.resolve(rel, decode_string(args[0])), "*"
        elif node.type == "object" and owner is not None:
            for k, v in object_pairs(node).items():
                v = _unwrap(v)
                if v is not None and v.type in ("identifier", "shorthand_property_identifier"):
                    self.ix.entries.append(Entry(kind, k, rel, line, pending=[(owner, ("r", _t(v), "", line, -1))]))
        if target is not None:
            self.pending_exports.append((kind, target, line, None, rel, local))

    @staticmethod
    def _decorators(node: Node) -> list[Node]:
        out = [c for c in node.children if c.type == "decorator"]
        prev = node.prev_named_sibling
        while prev is not None and prev.type in ("decorator", "comment"):
            if prev.type == "decorator":
                out.append(prev)
            prev = prev.prev_named_sibling
        return out

    @staticmethod
    def _dec_parts(dec: Node) -> tuple[str, list[Node], dict[str, Node]]:
        inner = dec.named_children[0] if dec.named_children else None
        if inner is None:
            return "", [], {}
        if inner.type == "call_expression":
            pos, kw = TypeScript._pos_kw(inner)
            return _t(inner.child_by_field_name("function")), pos, kw
        return _t(inner), [], {}

    def _class_entries(self, rel: str, node: Node, cls: str, decs: list[Node], node_fn: dict[int, Fn]) -> None:
        prefix = ""
        class_rules: list[tuple[dict, str]] = []
        for dec in decs:
            dotted, pos, kw = self._dec_parts(dec)
            if dotted.split(".")[-1] in self.class_prefix:
                if pos and pos[0].type in ("string", "template_string", "identifier", "member_expression"):
                    prefix = self.ix.consts.eval(self.name, rel, _t(pos[0]))[0]
                elif "path" in kw:
                    prefix = self.ix.consts.eval(self.name, rel, _t(kw["path"]))[0]
            for rx, rule in self.dec_rules:
                m = rx.search(dotted)
                if rule.get("on") == "class" and m:
                    hit = apply_rule(self, rel, rule, m, pos, kw, default_name=cls)
                    class_rules.append((rule, (hit.name if hit else cls) or cls))
        body = node.child_by_field_name("body")
        if body is None:
            return
        info = self.class_info.get((rel, cls), {})
        bases = [info.get("extends", "")] + info.get("implements", [])
        for member in body.named_children:
            fn = node_fn.get(member.id)
            if fn is None and member.type == "public_field_definition":
                value = _unwrap(member.child_by_field_name("value"))
                fn = node_fn.get(value.id) if value is not None else None
            if fn is None:
                continue
            line = member.start_point[0] + 1
            for rule, name in class_rules:
                if re.search(rule.get("via", "$^"), fn.name):
                    self.ix.entries.append(Entry(rule["kind"], name if rule.get("via_name") is None else f"{name}.{fn.name}",
                                                 rel, line, targets=[fn]))
            for rx, rule in self.dec_rules:
                if rule.get("on") == "extends" and any(b and rx.search(b) for b in bases) and re.search(rule.get("via", "$^"), fn.name):
                    self.ix.entries.append(Entry(rule["kind"], cls, rel, line, targets=[fn]))
            for dec in self._decorators(member):
                dotted, pos, kw = self._dec_parts(dec)
                for rx, rule in self.dec_rules:
                    if rule.get("on") in ("class", "extends"):
                        continue
                    m = rx.search(dotted)
                    if not m:
                        continue
                    hit = apply_rule(self, rel, rule, m, pos, kw, default_name=fn.symbol)
                    if hit is None:
                        continue
                    name = hit.name
                    if hit.kind == "http":
                        if hit.path is not None:
                            name = _http_name(hit.method, "/" + _join_path(prefix, hit.path).strip("/"))
                        else:
                            name = f"{rule.get('method', 'ANY')} {fn.symbol}"
                    self.ix.entries.append(Entry(hit.kind, name or fn.symbol, rel, line, targets=[fn]))
                    break

    def _file_entries(self, rel: str, src: bytes, root: Node, exports: dict[str, str], node_fn: dict[int, Fn], mod: Fn,
                      is_test: bool) -> bool:
        added = False
        rules = [(rx.search(rel), rule) for rx, rule in self.file_rules]
        rules = [(m, rule) for m, rule in rules if m]
        if self.directive_rules and src[:1] in (b"'", b'"', b"/", b" ", b"\n", b"\r", b"\t"):
            directive = _directive(src).decode("utf-8", "replace")
            if directive:
                rules += [(None, rule) for rx, rule in self.directive_rules if rx.search(directive)]
        for m, rule in rules:
            want = re.compile(rule.get("exports", "^default$"))
            route = ""
            if m is not None and m.lastindex:
                route = "/" + "/".join(s for s in (m.group(1) or "").split("/")
                                       if s and not (s.startswith("(") and s.endswith(")")) and not s.startswith("@") and s != "index")
            for exported, local in list(exports.items()):
                if not want.search(exported):
                    continue
                method = rule.get("method", "")
                if method[:1] == "$" and method[1:].isdigit():      # a group of `match`: `users.get.ts`
                    method = ((m.group(int(method[1:])) if m is not None and (m.lastindex or 0) >= int(method[1:]) else "") or "").upper()
                method = exported if method == "$export" else method
                if rule["kind"] == "http":
                    name = f"{method} {exported}" if m is None or rule.get("by_export") else _http_name(method, route)
                else:
                    name = rule.get("name", "") or route.lstrip("/") or exported
                line = 1
                targets, refs = [], []
                fn = self.top[rel].get(local)
                if fn is not None:
                    targets.append(fn)
                    line = fn.start
                else:
                    decl = self._top_declarator(root, local)
                    if decl is not None:
                        seen: set[int] = set()
                        before = len(self.ix.fns)
                        self._handler(rel, decl, mod, refs, targets, seen, node_fn)
                        added |= len(self.ix.fns) > before
                        line = decl.start_point[0] + 1
                    else:
                        refs.append(("r", local, "", 1, -1))
                self.ix.entries.append(Entry(rule["kind"], name, rel, line, targets=targets, pending=[(mod, r) for r in refs]))
        # programs: a shebang, a main guard, a package.json script or bin, or a file in a scripts directory
        program = self.pkg_programs.get(rel) if self.pkg_programs else None
        guessed = False
        if program is None and not is_test:
            if SHEBANG.match(src) or MAIN_GUARD.search(src):
                program = os.path.basename(rel)
            elif self.program_dirs.search(rel):
                program, guessed = os.path.basename(rel), True
        if program is not None and not is_test:
            kind = "main" if self.service_main.search(src) else "cli"
            e = Entry(kind, f"{'node' if kind == 'cli' else 'main'} {rel}", rel, 1, targets=[mod])
            if guessed:
                e.tag = "loop"          # listed only when a query is reached from it
            self.ix.entries.append(e)
        if is_test:
            self.ix.entries.append(Entry("test", rel, rel, 1, targets=[mod]))
        return added

    @staticmethod
    def _top_declarator(root: Node, name: str) -> Node | None:
        """The value a module-level `const name = ...` (or `export default ...`) is bound to."""
        for n in root.named_children:
            decl = n
            if n.type == "export_statement":
                if name == "default" and any(c.type == "default" for c in n.children):
                    return n.child_by_field_name("value")
                decl = n.child_by_field_name("declaration")
            if decl is None or decl.type not in ("lexical_declaration", "variable_declaration"):
                continue
            for d in decl.named_children:
                if d.type == "variable_declarator" and _t(d.child_by_field_name("name")) == name:
                    return d.child_by_field_name("value")
        return None

    # ---- linking ------------------------------------------------------------------------
    def finish(self):
        for fn in self.ix.fns:
            if fn.lang != self.name or fn.module or fn.inline or fn.lex is None:
                continue
            if not fn.lex.module and not fn.container:
                self.children.setdefault(fn.lex.id, {}).setdefault(fn.name, fn)
        self._wrapper_entries()
        self.argcalls.clear()
        # Temporal activities / workflows named by module
        for kind, target, line, _, rel, local in self.pending_exports:
            names = list(self.exports.get(target, {}).items())
            for exported, loc in names:
                fn = self.top[target].get(loc)
                if fn is not None and exported != "default":
                    self.ix.entries.append(Entry(kind, exported, fn.file, fn.start, targets=[fn]))
        # routers mounted on routers: resolve the mounted name to the file that declares it
        for parent, prefix, rel, (tfile, tname), owner in self.pending_mounts:
            child = self._binding(rel, tname) if not tfile else (tfile, self.exports.get(tfile, {}).get(tname, tname))
            if child is not None and child != parent:
                self.mounts[child].append((parent, prefix))
        for e, key, sep in self.entry_owner:
            pre = self._mount_prefix(key, sep, 0, set())
            if sep == ".":
                name = e.name.split(" ", 1)[-1] if " " in e.name else e.name
                full = ".".join(p for p in (pre or "", name) if p) if pre is not None else name
                e.name = f"{e.method or 'TRPC'} {full}"
            elif e.path is not None and pre:
                e.name = _http_name(e.method, _join_path(pre, e.path).rstrip("/") or "/")
            elif e.path is not None and pre is None:
                e.name = _http_name(e.method, _join_path("…", e.path))

    def _binding(self, rel: str, name: str, depth: int = 0) -> tuple[str, str] | None:
        """(file, local name) that a name in `rel` is bound to, through imports and re-exports."""
        imp = self.imports.get(rel, {}).get(name)
        if imp is None:
            return (rel, name)
        target, exported = imp
        if target is None or depth > 6:
            return None
        return self._exported_binding(target, exported, depth + 1)

    def _exported_binding(self, target: str, exported: str, depth: int = 0) -> tuple[str, str] | None:
        if depth > 8:
            return None
        local = self.exports.get(target, {}).get(exported)
        if local is not None:
            if local in self.imports.get(target, {}) and local not in self.top.get(target, {}):
                return self._binding(target, local, depth + 1)
            return (target, local)
        for names, nxt in self.reexports.get(target, ()):
            if names is None:
                hit = self._exported_binding(nxt, exported, depth + 1)
                if hit is not None and (hit[1] in self.top.get(hit[0], {}) or (hit[0], hit[1]) in self.members
                                        or (hit[0], hit[1]) in self.class_info or hit[1] in self.exports.get(hit[0], {}).values()):
                    return hit
            elif exported in names:
                return self._exported_binding(nxt, names[exported], depth + 1)
        return None

    def _mount_prefix(self, key: tuple[str, str], sep: str, depth: int, seen: set) -> str | None:
        ups = self.mounts.get(key)
        if not ups:
            return ""
        if len({u for u in ups}) > 1 or depth > 8 or key in seen:
            return None
        seen.add(key)
        parent, prefix = ups[0]
        up = self._mount_prefix(parent, sep, depth + 1, seen)
        if up is None:
            return None
        if sep == ".":
            return ".".join(p for p in (up, prefix) if p)
        return _join_path(up, prefix)

    def _fn_of(self, binding: tuple[str, str] | None) -> list[Fn]:
        if binding is None:
            return []
        fn = self.top.get(binding[0], {}).get(binding[1])
        return [fn] if fn is not None else []

    def _class_of(self, rel: str, name: str) -> tuple[str, str] | None:
        """(file, class) for a class name as seen from `rel`: declared here, imported, or unique in the repo."""
        if (rel, name) in self.class_info:
            return (rel, name)
        b = self._binding(rel, name) if name in self.imports.get(rel, {}) else None
        if b is not None and b in self.class_info:
            return b
        files = self.classes.get(name)
        if files and len(set(files)) == 1:
            return (files[0], name)
        return None

    def _methods(self, cls: tuple[str, str] | None, name: str, depth: int = 0, down: bool = True) -> list[Fn]:
        """`name` on a class: its own method, an inherited one, or the implementations of an interface."""
        if cls is None or depth > 6:
            return []
        own = self.members.get(cls, {}).get(name)
        if own:
            return list(own)
        info = self.class_info.get(cls)
        if info is not None and info["extends"]:
            up = self._methods(self._class_of(cls[0], info["extends"]), name, depth + 1, down=False)
            if up:
                return up
        if down:
            subs = self.subtypes.get(cls[1], ())
            if 0 < len(subs) <= 8:
                out: list[Fn] = []
                for sub in subs:
                    out += self.members.get(sub, {}).get(name, [])
                return out
        return []

    def _typed(self, rel: str, type_name: str, name: str) -> list[Fn]:
        cls = self._class_of(rel, type_name)
        if cls is not None:
            return self._methods(cls, name)
        subs = self.subtypes.get(type_name, ())        # an interface: the classes that implement it
        if 0 < len(subs) <= 8:
            out: list[Fn] = []
            for sub in subs:
                out += self._methods(sub, name, down=False)
            return out
        return []

    def _member_of(self, binding: tuple[str, str] | None, name: str, depth: int = 0) -> list[Fn]:
        """`X.name` where X is an exported object, class or instance."""
        if binding is None or depth > 4:
            return []
        own = self.members.get(binding, {}).get(name)
        if own:
            return list(own)
        ref = self.objrefs.get(binding, {}).get(name)
        if ref is not None:
            return self._fn_of(self._binding(binding[0], ref))
        if binding in self.class_info:
            return self._methods(binding, name)
        cls = self.modvars.get(binding)
        if cls:
            return self._typed(binding[0], cls, name)
        return []

    def _owner_class(self, fn: Fn) -> tuple[str, str] | None:
        f = fn
        while f is not None:
            key = self.fn_class.get(f.id)
            if key is not None:
                return key
            if f.container and (f.file, f.container) in self.members:
                return (f.file, f.container)
            f = f.lex
        return None

    def resolve(self, fn, call, depth: int = 0):
        _, name, qual, _, nargs = call
        if nargs == -2:         # a render: a "use client" component runs in the browser, not on this request
            return [t for t in self.resolve(fn, call[:4] + (-1,), depth) if t.file not in self.client_files]
        rel = fn.file
        if qual.startswith("import:"):
            target = qual[7:]
            if name == "default":
                return self._fn_of(self._exported_binding(target, "default"))
            return self._fn_of(self._exported_binding(target, name))
        if not qual:
            f = fn
            while f is not None:
                kids = self.children.get(f.id)
                if kids and name in kids:
                    return [kids[name]]
                dyn = f.extra.get("$imp") if isinstance(f.extra, dict) else None
                if dyn and name in dyn:
                    target, exported = dyn[name]
                    return self._fn_of(self._exported_binding(target, "default" if exported == "*" else exported)) if target else []
                alias = f.extra.get("$alias") if isinstance(f.extra, dict) else None
                if alias and name in alias and depth < 3:
                    source, member = alias[name]
                    return self.resolve(fn, (call[0], member, source, call[3], nargs), depth + 1)
                f = f.lex
            top = self.top.get(rel, {}).get(name)
            if top is not None:
                return [top]
            imp = self.imports.get(rel, {}).get(name)
            if imp is not None:
                target, exported = imp
                if target is None:
                    return []
                return self._fn_of(self._exported_binding(target, "default" if exported == "*" else exported))
            return []
        if qual in ("this", "super"):
            cls = self._owner_class(fn)
            if cls is None:
                return []
            if qual == "super":
                info = self.class_info.get(cls)
                return self._methods(self._class_of(cls[0], info["extends"]), name, down=False) if info and info["extends"] else []
            return self._methods(cls, name)
        if qual.startswith("this."):
            field = qual[5:]
            cls = self._owner_class(fn)
            if cls is not None and "." not in field:
                seen = 0
                cur = cls
                while cur is not None and seen < 5:
                    info = self.class_info.get(cur)
                    tt = info["fields"].get(field) if info else None
                    if tt:
                        return self._typed(cur[0], tt, name)
                    cur = self._class_of(cur[0], info["extends"]) if info and info["extends"] else None
                    seen += 1
            return self._fuzzy(fn, name)
        if qual.startswith("new:"):
            return self._typed(rel, qual[4:], name)
        if qual.startswith("call:"):
            return self._via_call(fn, qual[5:], name, depth) or self._fuzzy(fn, name)
        if qual == "?":
            return self._fuzzy(fn, name)
        if "." not in qual:
            f = fn
            while f is not None:
                extra = f.extra if isinstance(f.extra, dict) else None
                if extra:
                    tt = extra.get(qual)
                    if isinstance(tt, str) and tt.startswith("tag:"):
                        return self._layer_method(fn, tt[4:], name)
                    if isinstance(tt, str) and tt.startswith("call:"):
                        got = self._via_call(f, tt[5:], name, depth)
                        if got:
                            return got
                        break
                    if isinstance(tt, str) and tt:
                        return self._typed(f.file, tt, name)
                    dyn = extra.get("$imp")
                    if dyn and qual in dyn:
                        target, exported = dyn[qual]
                        if target is None:
                            return []
                        if exported == "*":
                            return self._fn_of(self._exported_binding(target, name)) or \
                                self._member_of(self._exported_binding(target, "default"), name)
                        return self._member_of(self._exported_binding(target, exported), name)
                f = f.lex
            imp = self.imports.get(rel, {}).get(qual)
            if imp is not None:
                target, exported = imp
                if target is None:
                    return []
                if exported == "*":
                    return self._fn_of(self._exported_binding(target, name)) or \
                        self._member_of(self._exported_binding(target, "default"), name)
                return self._member_of(self._exported_binding(target, exported), name)
            local = self._member_of((rel, qual), name)
            if local:
                return local
            if qual[:1].isupper():
                cls = self._class_of(rel, qual)
                if cls is not None:
                    return self._methods(cls, name)
        return self._fuzzy(fn, name)

    def _via_call(self, fn: Fn, callee: str, name: str, depth: int) -> list[Fn]:
        """`getService().method()`: the method of the class that `getService` returns."""
        if depth > 3:
            return []
        qual, _, last = callee.rpartition(".")
        if qual and qual != "this" and "." in qual:
            return []
        out: list[Fn] = []
        for target in self.resolve(fn, ("c", last, qual, 0, -1), depth + 1)[:3]:
            tt = self.returns.get(target.id)
            if tt:
                out += self._typed(target.file, tt, name)
        return out

    def _fuzzy(self, fn: Fn, name: str) -> list[Fn]:
        if name in self.ambiguous:
            return []
        return self.by_unique_name(fn, name, -1, methods=True, same_file_max=1, repo_wide=True)


# ---- registration ---------------------------------------------------------------------------
_TS_STR = r"(?:\"[^\"\n]*\"|'[^'\n]*'|`[^`\n$]*`|[A-Za-z_$][\w$.]*)"
origins.LANGS["typescript"] = TypeScript
origins.Consts.PATTERNS["typescript"] = re.compile(
    (r"(?m)^[ \t]*(?:export\s+)?(?:const|let|var|static|readonly|public|private|protected)(?:\s+(?:static|readonly))*\s+"
     r"([A-Za-z_$][\w$]*)[ \t]*(?::[ \t]*[\w<>\[\], .|]+)?=[ \t]*(" + _TS_STR + r"(?:[ \t]*\+[ \t]*" + _TS_STR + r")*)[ \t]*(?:as\s+const)?;?[ \t]*$").encode())
origins.CONST_DECL["typescript"] = re.compile(r"\b(?:const|let|var|static|readonly)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=(?!=)")
