"""Static Next.js GET → imported function → returned SQL alternatives.

Only follow a directly returned JSON binding. Keep driver and conditional branches
separate, and never evaluate a template or export SQL literals.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re

import sqlglot
from sqlglot import exp
from tree_sitter import Parser

from ..kinds.ui.inventory import Source, parse_imports
from ..kinds.ui.markup import LANG_TSX
from .source_trace import step


def _text(n):
    return n.text.decode("utf8", "replace") if n else ""


def _line(n):
    return n.start_point.row + 1


def _only(seq):
    found = list(seq)
    return found[0] if len(found) == 1 else None


def _read(root, file):
    path = root.root / file
    if file not in root.paths or path.resolve() != path or not path.is_file():
        return b""
    return root.read(file) or b""


def _module(root, file):
    tree = Parser(LANG_TSX).parse(_read(root, file)).root_node
    return [] if tree.has_error else tree.named_children


def _fn(nodes, name, exported=True):
    def matches():
        for n in nodes:
            if n.type == "export_statement":
                n = n.child_by_field_name("declaration")
            elif exported:
                continue
            if n and n.type == "function_declaration" and _text(n.child_by_field_name("name")) == name:
                yield n
    return _only(matches())


def _resolve(root, file, spec):
    if spec.startswith("@/"):
        cfg = json.loads(_read(root, "tsconfig.json"))
        opts = cfg.get("compilerOptions") if isinstance(cfg, dict) else None
        if not isinstance(opts, dict):
            return None
        if opts.get("baseUrl", ".") != "." or opts.get("paths") != {"@/*": ["./src/*"]}:
            return None
        path = root.root / "src" / spec[2:]
    elif spec.startswith("."):
        path = (root.root / file).parent / spec
    else:
        return None
    path = Path(os.path.normpath(path))
    if not path.is_relative_to(root.root):
        return None
    base = path.relative_to(root.root).as_posix()
    return _only(base + ext for ext in (".ts", "/index.ts") if base + ext in root.paths)


def _service(root, file, name):
    nodes = _module(root, file)
    direct = _fn(nodes, name)
    if direct:
        return file, direct, nodes, []
    matches = []
    for n in nodes:
        if n.type != "export_statement":
            continue
        export = re.fullmatch(r"""export\s+\*\s+from\s+['"]([^'"]+)['"];?""", _text(n))
        if not export:
            return None
        target = _resolve(root, file, export[1])
        if not target:
            return None
        child = _module(root, target)
        func = _fn(child, name)
        if func:
            matches.append((target, func, child, [step("include", name, file, _line(n))]))
    return _only(matches)


def _response(nodes, handler):
    stmts = handler.child_by_field_name("body").named_children
    ret = _only(n for n in stmts if n.type == "return_statement")
    binding = re.fullmatch(r"return\s+json\((\w+)\);?", _text(ret))
    if not binding:
        return
    decl = _only(d for n in stmts if n.type == "lexical_declaration" and _text(n).startswith("const ")
                 for d in n.named_children if _text(d.child_by_field_name("name")) == binding[1])
    if not decl:
        return
    value = decl.child_by_field_name("value")
    if value and value.type == "await_expression":
        value = value.named_children[0]
    if not value or value.type != "call_expression":
        return
    name = _text(value.child_by_field_name("function"))
    for n in nodes:
        if n.type == "import_statement":
            imported = parse_imports(_text(n)).get(name)
            if imported:
                return *imported, n, value


def _branches(func, nodes, file):
    body = func.child_by_field_name("body")
    for ret in body.named_children:
        if ret.type != "return_statement" or not re.match(r"return\s+runQuery\(", _text(ret)):
            continue
        args = ret.named_children[0].child_by_field_name("arguments")
        if not args or not args.named_children or args.named_children[0].type != "object":
            return
        for pair in args.named_children[0].named_children:
            branch = re.fullmatch(r"\[(\w+)\]:\s*\(\)\s*=>\s*(\w+)\(\.\.\.args\)", _text(pair))
            if branch and (fn := _fn(nodes, branch[2], False)):
                yield fn, [step("function", f"{branch[1]} → {branch[2]}", file, _line(pair), "inferred"),
                           step("function", branch[2], file, _line(fn))]
        return
    yield func, []


def _templates(fn):
    stack = [fn.child_by_field_name("body")]
    while stack:
        n = stack.pop()
        if n.type in ("statement_block", "if_statement"):
            stack.extend(reversed(n.named_children))
        if n.type == "return_statement" and n.named_children:
            call = n.named_children[0]
            if call.type == "call_expression" and _text(call.child_by_field_name("function")) == "rawQuery":
                args = call.child_by_field_name("arguments").named_children
                if args and args[0].type == "template_string":
                    yield args[0]


def _aggregate(expr):
    while isinstance(expr, (exp.Cast, exp.Paren)):
        expr = expr.this
    window = isinstance(expr, exp.Window)
    if window:
        if any(expr.args.get(k) for k in ("partition_by", "order", "spec", "alias")) or not isinstance(expr.this, exp.Sum):
            return None
        expr = expr.this.this
    if isinstance(expr, exp.Count) and isinstance(expr.this, exp.Star) and not expr.expressions:
        return "sum(count(*)) over ()" if window else "count(*)"


def _sql(template, file, keys):
    # A template is not a complete SQL program. Parse only its static projection
    # through the first FROM table, keeping interpolation line offsets intact.
    source = bytearray(template.text)
    for n in template.named_children:
        if n.type == "template_substitution":
            a = n.start_byte - template.start_byte
            source[a:a + len(n.text)] = re.sub(rb"[^\n]", b"?", n.text)
    sql = source[1:-1].decode("utf8", "replace")
    select = re.match(r"\s*(select)\b", sql, re.I)
    table = re.search(r"\bfrom\s+([a-z_]\w*)\b(?!\.)", sql, re.I)
    if not select or not table or re.search(r"--|/\*|;|\bunion\b", sql, re.I):
        return []
    # Stand in for dynamically formatted values. Never infer an expression from
    # interpolations or send literals to the console.
    projection = re.sub(r"\?+", "NULL", sql[:table.end()])
    try:
        query = sqlglot.parse_one(projection, dialect="postgres")
    except sqlglot.errors.SqlglotError:
        return []
    if not isinstance(query, exp.Select):
        return []
    origin = query.args.get("from_") or query.args.get("from")
    if not origin or not isinstance(origin.this, exp.Table) or origin.this.name != table[1]:
        return []
    start = _line(template)
    result = [step("query", "SELECT · rawQuery", file, start + sql.count("\n", 0, select.start(1)), "inferred")]
    for field in query.expressions:
        if not isinstance(field, exp.Alias) or field.alias not in keys or not re.fullmatch(r"\w+", field.alias):
            continue
        label = _aggregate(field.this)
        line = field.args["alias"].meta.get("line")
        if label and line and query.named_selects.count(field.alias) == 1:
            result.append(step("calculation", f"{field.alias} ← {label}", file, start + line - 1))
    result.append(step("table", table[1], file, start + sql.count("\n", 0, table.start(1))))
    for i, raw in enumerate(sql.splitlines(), start):
        if re.fullmatch(r"(?i)(group by [\w.]+|limit \d+)", raw.strip()):
            result.append(step("clause", raw.strip(), file, i, "inferred"))
    return result


def trace(root, url, fields):
    if not re.fullmatch(r"/api/(?:[\w-]+|\[\w+\])(?:/(?:[\w-]+|\[\w+\]))*", url):
        return []
    paths = []
    try:
        if not isinstance(root, Source):
            root = Source(root.resolve())
        file = _only(f"{base}{url}/route.ts" for base in ("app", "src/app")
                     if f"{base}{url}/route.ts" in root.paths)
        if not file:
            return []
        nodes = _module(root, file)
        handler = _fn(nodes, "GET")
        if not handler:
            return []
        common = [step("handler", "GET", file, _line(handler))]
        paths = [common]
        response = _response(nodes, handler)
        if not response:
            return paths
        spec, name, imp, call = response
        target = _resolve(root, file, spec)
        service = target and _service(root, target, name)
        if not service:
            return paths
        path, fn, module, exports = service
        common.extend([step("function", name, file, _line(call)), step("include", name, file, _line(imp)),
                       *exports, step("function", name, path, _line(fn))])
        keys = {f.split(".")[-1] for f in fields}
        return [common + branch + sql for provider, branch in _branches(fn, module, path)
                for template in _templates(provider) if (sql := _sql(template, path, keys))] or paths
    except (OSError, ValueError, RuntimeError):
        return paths
