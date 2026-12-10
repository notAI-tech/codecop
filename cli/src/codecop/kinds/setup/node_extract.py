"""Discovery of the setup kind for Node (TypeScript and JavaScript, tree-sitter; nothing is imported or run): an object
built, or a config file parsed, inside a function, where one build per process would serve every call.

What is found (`what`):
  zod.object          a zod schema with an object in it built in the function (`z.object({...})`, the outermost expression)
  joi.object          a Joi schema built in the function (`Joi.object({...})`)
  ajv.compile         `ajv.compile(schema)` in the function: with a `new Ajv()` of the function, or a schema literal written
                      in the call, the schema is compiled on every call (Ajv caches by the schema object: a module constant
                      on a shared instance is compiled once, which the measurement shows as `setup.already_shared`)
  intl.<Class>        `new Intl.NumberFormat / DateTimeFormat / Collator / PluralRules / RelativeTimeFormat / ListFormat /
                      Segmenter / DisplayNames(...)`
  handlebars.compile  `Handlebars.compile(src)` (the template is compiled at its first render: every call when built per call)
  ejs.compile         `ejs.compile(src)`
  file.json|yaml      `JSON.parse(fs.readFileSync(P))`, `JSON.parse(await readFile(P))`, `yaml.load(...)` / `YAML.parse(...)`
                      of a fixed path

Not here, on purpose: `new RegExp(...)` in a function is the regex kind's `compile_per_call`; an HTTP agent, a Redis, Prisma
or database client built in a function is the calls kind's `client_per_call`.

Level a replays only a shape (the Python kind's rule): the property count and depth of a schema, the class and whether it
has options of an Intl formatter, the length and tag counts of a template, the size and format of the file (never its
content). A build whose argument is a parameter of the function varies per call (`varies`); one whose argument is a value
defined in another file is not replayed (`snippet`: not judged). Set aside: module level, on `this`, behind a guard, in a
start-up, cached or memoised function, returned by a factory (the calls kind's client rules), browser code.
"""

from __future__ import annotations

import re
from pathlib import Path

from ...discover.base import read_text
from ..calls.extract import BROWSER_TREE, SERVER_FILE, _ts_async, _ts_client_aside, _ts_fn, _ts_imports, _ts_name, _ts_resolve
from ..regex.extract import _ancestors, _line, _t, _walk, browser_path, parser, vendored
from .extract import _file_facts, _template_shape

TRIGGER = re.compile(r"\bzod\b|\bjoi\b|\bajv\b|Intl\.|handlebars|\bejs\b|JSON\.parse\(|js-yaml|['\"]yaml['\"]", re.I)
INTL = {"NumberFormat", "DateTimeFormat", "Collator", "PluralRules", "RelativeTimeFormat", "ListFormat", "Segmenter", "DisplayNames"}
SCHEMA_LIBS = {"zod": "zod", "joi": "joi", "@hapi/joi": "joi"}
TEMPLATE_LIBS = {"handlebars": "handlebars", "ejs": "ejs"}
YAML_LIBS = {"js-yaml": ("load", "safeLoad"), "yaml": ("parse",)}
READS = {"readFileSync", "readFile"}
SCHEMA_USE = {"parse", "safeParse", "parseAsync", "safeParseAsync", "validate", "validateAsync", "assert", "attempt"}
LOOPS = ("for_in_statement", "for_statement")
PER_ITEM_CALLBACK = {"map", "forEach", "filter", "reduce", "flatMap", "some", "every", "find", "sort"}
MEMO = re.compile(r"(?i)(^|\.)(use(Memo|Callback|State|Ref)|memo(ize|ise)?|once|cache|cached|lazy|singleton)$")
FILE_EXT = {".json": "json", ".yaml": "yaml", ".yml": "yaml"}


def _root(callee):
    """The identifier a call chain starts at (`z` of `z.object({...}).strict()`), or None."""
    n = callee
    while n is not None:
        if n.type == "identifier":
            return n
        if n.type == "member_expression":
            n = n.child_by_field_name("object")
        elif n.type == "call_expression":
            n = n.child_by_field_name("function")
        else:
            return None
    return None


def _lib_of(call, imports, libs: dict) -> str:
    r = _root(call.child_by_field_name("function"))
    ref = imports.get(_t(r)) if r is not None else None
    return libs.get(ref[0], "") if ref else ""


def _yaml(callee, imports) -> str:
    """The YAML package whose parse function `callee` is ('' for none)."""
    r = _root(callee)
    ref = imports.get(_t(r)) if r is not None else None
    if not ref or ref[0] not in YAML_LIBS:
        return ""
    name = _t(callee).split(".")[-1]
    return ref[0] if name in YAML_LIBS[ref[0]] else ""


def _schema_shape(node) -> dict:
    """Property count and object depth of a schema expression, from its syntax."""
    def depth(n) -> int:
        here = 1 if n.type == "object" else 0
        return here + max([depth(c) for c in n.named_children] or [0])
    props = sum(1 for x in _walk(node) if x.type in ("pair", "shorthand_property_identifier"))
    return {"props": max(1, min(props, 200)), "depth": max(1, min(depth(node), 6))}


def _params(fn) -> set[str]:
    ps = fn.child_by_field_name("parameters") if fn is not None else None
    if ps is None:
        p1 = fn.child_by_field_name("parameter") if fn is not None else None
        return {_t(p1)} if p1 is not None else set()
    return {_t(c) for c in _walk(ps) if c.type in ("identifier", "shorthand_property_identifier_pattern")}


def _uses(node, names: set[str]) -> bool:
    return bool(names) and any(x.type == "identifier" and _t(x) in names for x in _walk(node))


def _string(node, consts: dict) -> str | None:
    if node is None:
        return None
    if node.type == "string" or (node.type == "template_string" and not any(c.type == "template_substitution" for c in node.named_children)):
        return _t(node)[1:-1]
    if node.type == "identifier" and isinstance(consts.get(_t(node)), str):
        return consts[_t(node)]
    return None


def _fixed_path(node, consts: dict) -> str | None:
    """A path the code fixes: a literal, a module constant, `path.join(__dirname, 'a', 'b.json')`, `path.resolve(process.cwd(), 'x')`."""
    s = _string(node, consts)
    if s is not None:
        return s
    if node is not None and node.type == "call_expression" and re.search(r"(^|\.)(join|resolve)$", _t(node.child_by_field_name("function"))):
        args = node.child_by_field_name("arguments")
        parts = []
        for a in args.named_children if args is not None else []:
            lit = _string(a, consts)
            if lit is not None:
                parts.append(lit)
            elif not re.fullmatch(r"__dirname|process\.cwd\(\)|import\.meta\.dirname", _t(a)):
                return None
        return "/".join(parts) if parts else None
    return None


def _read_path(node, imports, consts):
    """The fixed path `node` reads when it is `fs.readFileSync(P, ..)` / `await fs.promises.readFile(P, ..)`, else None."""
    while node is not None and node.type in ("await_expression", "parenthesized_expression", "as_expression"):
        node = node.named_children[0] if node.named_children else None
    if node is None or node.type != "call_expression":
        return None
    f = node.child_by_field_name("function")
    if f is not None and f.type == "member_expression" and _t(f.child_by_field_name("property")) == "toString":
        return _read_path(f.child_by_field_name("object"), imports, consts)
    name = _t(f).split(".")[-1] if f is not None else ""
    if name not in READS:
        return None
    ref = imports.get(_t(_root(f))) if _root(f) is not None else None
    if not (ref and ref[0].replace("node:", "") in ("fs", "fs/promises", "fs-extra")) and not _t(f).startswith("fs."):
        return None
    args = node.child_by_field_name("arguments")
    a = args.named_children if args is not None else []
    return _fixed_path(a[0], consts) if a else None


def ts_sites(root: Path, files: list[str]) -> list[dict]:
    out: list[dict] = []
    for rel in files:
        if rel.endswith(".d.ts") or ".min." in rel:
            continue
        src = read_text(Path(root) / rel)
        if not src or not TRIGGER.search(src) or vendored(rel, src):
            continue
        tree = parser("tsx" if rel.endswith((".tsx", ".jsx", ".js", ".mjs", ".cjs")) else "ts").parse(src.encode())
        out.extend(_file(Path(root), rel, src, tree))
    return out


def _file(root: Path, rel: str, src: str, tree) -> list[dict]:
    imports = _ts_imports(tree)
    browser = (browser_path(rel) or bool(re.match(r"\s*['\"]use client['\"]", src)) or bool(BROWSER_TREE.search(rel))) \
        and not SERVER_FILE.search(rel)
    lines = src.splitlines()
    consts: dict = {}           # module-level string constants and object literals (their node)
    ajv_names: dict = {}        # variable -> the function id it was built in (None: module level)
    for n in _walk(tree.root_node):
        if n.type != "variable_declarator":
            continue
        nm, v = n.child_by_field_name("name"), n.child_by_field_name("value")
        if nm is None or v is None or nm.type != "identifier":
            continue
        fn, _ = _ts_fn(n)
        if v.type == "new_expression" and re.search(r"(^|\.)Ajv\w*$", _t(v.child_by_field_name("constructor"))):
            ajv_names[_t(nm)] = fn.id if fn is not None else None
        elif fn is None and v.type in ("string", "template_string"):
            s = _string(v, {})
            if s is not None:
                consts[_t(nm)] = s
        elif fn is None and v.type in ("object", "as_expression", "satisfies_expression"):
            consts[_t(nm)] = v
    out: list[dict] = []
    taken: list[tuple[int, int]] = []
    for n in _walk(tree.root_node):
        if n.type not in ("call_expression", "new_expression"):
            continue
        if any(a <= n.start_byte and n.end_byte <= b for a, b in taken):
            continue            # inside a build already recorded (a nested schema)
        fn, sym = _ts_fn(n)
        if fn is None:
            continue            # module level: built once
        params = _params(fn)
        callee = n.child_by_field_name("constructor") or n.child_by_field_name("function")
        args = n.child_by_field_name("arguments")
        a = [x for x in (args.named_children if args is not None else []) if x.type != "comment"]
        what, lib, shape, state = "", "", {}, "replay"
        ct = _t(callee)
        if n.type == "new_expression" and ct.startswith("Intl.") and ct.split(".")[-1] in INTL:
            what, shape = f"intl.{ct.split('.')[-1]}", {"cls": ct.split(".")[-1], "options": len(a) > 1}
            if _uses(args, params):
                state = "varies"
        elif n.type == "call_expression" and ".object(" in _t(n) and _lib_of(n, imports, SCHEMA_LIBS):
            # the outermost expression of the chain is one build (z.object({...}).strict()), without the use at its end
            while callee is not None and callee.type == "member_expression" and _t(callee.child_by_field_name("property")) in SCHEMA_USE \
                    and callee.child_by_field_name("object").type == "call_expression":
                n = callee.child_by_field_name("object")
                callee = n.child_by_field_name("function")
            if ".object(" not in _t(n):
                continue
            lib = _lib_of(n, imports, SCHEMA_LIBS)
            what, shape = f"{lib}.object", _schema_shape(n)
            if _uses(n, params):
                state = "varies"
        elif n.type == "call_expression" and callee is not None and callee.type == "member_expression" \
                and _t(callee.child_by_field_name("property")) == "compile" and a:
            obj = callee.child_by_field_name("object")
            tlib = _lib_of(n, imports, TEMPLATE_LIBS)
            inline_ajv = obj is not None and obj.type in ("new_expression", "parenthesized_expression") and "Ajv" in _t(obj)
            if tlib:
                what, lib = f"{tlib}.compile", tlib
                s = _string(a[0], consts)
                if s is not None:
                    shape = _template_shape(s) if tlib == "handlebars" else \
                        {"chars": len(s), "vars": max(1, len(re.findall(r"<%[=-]", s))), "blocks": len(re.findall(r"forEach|for\s*\(", s))}
                else:
                    state = "varies" if _uses(a[0], params) else "snippet"
            elif inline_ajv or (obj is not None and obj.type == "identifier" and _t(obj) in ajv_names):
                what, lib = "ajv.compile", "ajv"
                new_instance = inline_ajv or ajv_names.get(_t(obj)) == fn.id
                lit = a[0] if a[0].type == "object" else consts.get(_t(a[0])) if a[0].type == "identifier" else None
                if lit is not None and not isinstance(lit, str):
                    shape = {**_schema_shape(lit), "new_instance": new_instance, "schema": "inline" if a[0].type == "object" else "const"}
                    shape["props"] = max(1, shape["props"] // 2)        # `name: {type: ...}`: two pairs a property
                else:
                    state = "varies" if _uses(a[0], params) else "snippet"
        elif n.type == "call_expression" and a and (ct == "JSON.parse" or _yaml(callee, imports)):
            p = _read_path(a[0], imports, consts)
            if p is None:
                continue
            ylib = "" if ct == "JSON.parse" else _yaml(callee, imports)
            fam = "json" if ct == "JSON.parse" else "yaml"
            what, lib, shape = f"file.{fam}", ylib, {"path": p, **_file_facts(root, rel, p)}
        if not what:
            continue
        taken.append((n.start_byte, n.end_byte))
        fname = _ts_name(fn) or (sym or "an inline handler")
        aside = _ts_client_aside(n, fn)
        if aside.startswith("a factory") and n.parent is not None and n.parent.type == "variable_declarator":
            # `return s.validate(x)` returns a use of the build, not the build: only `return s` hands it to the caller
            var = re.escape(_t(n.parent.child_by_field_name("name")))
            if not re.search(rf"\breturn\s+{var}\s*(;|\}}|$)", _t(fn.child_by_field_name("body")), re.M):
                aside = ""
        outer = fn.parent.parent if fn.parent is not None and fn.parent.type == "arguments" else None
        outer_callee = _t(outer.child_by_field_name("function")) if outer is not None and outer.type == "call_expression" else ""
        if not aside and MEMO.search(outer_callee):
            aside = "built in a cached function"
        loop = "each" if outer_callee.split(".")[-1] in PER_ITEM_CALLBACK else ""
        for anc in _ancestors(n):
            if anc == fn:
                break
            if anc.type in LOOPS:
                loop = "each"
        ln = _line(n)
        code = lines[ln - 1].strip()[:160] if 0 < ln <= len(lines) else ""
        out.append({"file": rel, "line": ln, "end_line": n.end_point[0] + 1, "language": "typescript", "runtime": "node", "symbol": sym,
                    "function": fname, "scenario": "setup_per_call", "call": what, "what": what, "lib": lib, "shape": shape, "state": state,
                    "expr": "", "source_expr": "", "text": f"setup:{what}:{code}", "code": code, "in_function": True, "in_async": _ts_async(fn),
                    "loop": loop, "aside": aside, "browser": browser})
    return out


__all__ = ["ts_sites"]
