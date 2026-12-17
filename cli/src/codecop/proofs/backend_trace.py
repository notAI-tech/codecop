"""Static Rust response traces. Follow explicit imports and re-exports, never global name matches."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache
from pathlib import Path
import os
import re

import sqlglot
from sqlglot import exp
from tree_sitter import Language, Parser
import tree_sitter_rust

from ..discover.origins import Rust
from . import change


_index = ContextVar("backend_trace_index", default=None)


@contextmanager
def scope():
    """Reuse source and syntax trees within one checkout inspection only."""
    token = _index.set({})
    try:
        yield
    finally:
        _index.reset(token)


def _text(node):
    return node.text.decode("utf8", "replace") if node else ""


def _line(node):
    return node.start_point.row + 1


def _walk(node):
    stack = [node] if node else []
    while stack:
        n = stack.pop()
        yield n
        if n.type not in ("line_comment", "block_comment", "string_literal", "raw_string_literal", "function_item"):
            stack.extend(reversed(n.named_children))


def _step(kind, path, line, label, confidence="linked"):
    return dict(kind=kind, file=path.as_posix(), line=line, label=label, confidence=confidence)


def _module(folder, name):
    return (folder / (name + ".rs"), folder / name / "mod.rs")


class _Source:
    def __init__(self, root):
        self.root = root
        self.files = {Path(p) for p in change.git(root, "ls-files", "-z", "--cached", "--others",
                                                  "--exclude-standard", "--", "*.rs", "*.sql", ok=True).split("\0") if p}
        self.crates = {}
        for path in self.files:
            if path.name == "lib.rs" and path.parent.name == "src":
                self.crates.setdefault(path.parent.parent.name.replace("-", "_"), []).append(path)
        self.constants = {}
        self.parser = Parser(Language(tree_sitter_rust.language()))
        # Own caches on this instance so edits between inspections are visible.
        self.read = cache(self.read)
        self.parse = cache(self.parse)

    def read(self, path):
        disk = self.root / path
        if path not in self.files or path.is_absolute() or ".." in path.parts or disk.resolve() != disk or not disk.is_file():
            return b""
        return disk.read_bytes()

    def parse(self, path):
        methods, imports, statements = {}, {}, {}
        root = self.parser.parse(self.read(path)).root_node
        for node in root.named_children:
            name = _text(node.child_by_field_name("name"))
            if node.type == "function_item":
                methods.setdefault(name, []).append(node)
            elif node.type == "use_declaration":
                for parts, alias in Rust._expand_use(_text(node.child_by_field_name("argument"))):
                    if parts:
                        imports[alias or parts[-1]] = parts
            elif node.type in ("const_item", "static_item"):
                self.constants[path, name] = node
                for n in _walk(node):
                    if n.type == "macro_invocation":
                        hit = re.fullmatch(r'include_str!\(\s*"([\w./-]+\.sql)"\s*\)', _text(n))
                        if hit:
                            statements[name] = (Path(os.path.normpath(path.parent / hit[1])), _line(n))
        return methods, imports, statements

    def resolve(self, path, parts):
        # Rust super::, crate:: and library re-exports. Stop at ambiguity or a cycle.
        seen = set()
        while (path, parts[0]) not in seen:
            seen.add((path, parts[0]))
            methods, imports, _ = self.parse(path)
            name, *rest = parts
            if not rest and len(methods.get(name, [])) == 1:
                return path, methods[name][0]
            if name in imports:
                parts = [*imports[name], *rest]
                if parts[0] != name:
                    continue
                name, *rest = parts
            if not rest:
                break
            folder = path.parent
            if name == "crate":
                base = next((p for p in path.parents if p.name == "src"), folder)
                candidates = (base / "lib.rs", base / "main.rs")
            elif name == "super" and len(rest) > 1:
                name, *rest = rest
                candidates = _module(folder.parent if path.name == "mod.rs" else folder, name)
            else:
                folder = folder if path.stem in ("mod", "lib", "main") else folder / path.stem
                candidates = _module(folder, name)
                if not any(p in self.files for p in candidates):
                    candidates = self.crates.get(name, ())
            existing = [p for p in candidates if p in self.files]
            if len(existing) != 1:
                break
            path, parts = existing[0], rest

    def calls(self, path, fn):
        for n in _walk(fn.child_by_field_name("body") or fn.child_by_field_name("value")):
            if n.type != "call_expression":
                continue
            target = _text(n.child_by_field_name("function"))
            if re.fullmatch(r"(?:\w+::)*[a-z_]\w*", target):
                dest = self.resolve(path, target.split("::"))
                if dest:
                    yield _step("function", path, _line(n), target), dest


def _accumulators(fn):
    """Rust map.entry(key).or_default() += amount, grouped by the map field."""
    writes = {}
    for node in _walk(fn.child_by_field_name("body")):
        if node.type != "compound_assignment_expr":
            continue
        text = " ".join(_text(node).split())
        m = re.fullmatch(r"\*\w+\.(\w+)\.entry\((\w+)\.(\w+)(?:\.clone\(\))?\)"
                         r"\.or_default\(\)\s*\+=\s*\2\.(\w+)", text)
        if m:
            writes.setdefault(m[1], []).append((_line(node), m[3], m[4]))
    return writes


def _calcs(path, fn, fields):
    writes = _accumulators(fn)
    for node in _walk(fn.child_by_field_name("body")):
        if node.type == "field_initializer":
            field = node.child_by_field_name("field")
            value = node.child_by_field_name("value")
        elif node.type == "assignment_expression":
            field = node.child_by_field_name("left").child_by_field_name("field")
            value = node.child_by_field_name("right")
        else:
            continue
        if _text(field) not in fields or not value:
            continue
        if node.type == "field_initializer" and len(fields) > 1:
            siblings = {_text(n.child_by_field_name("field")) for n in node.parent.named_children}
            if len(siblings & fields) == 1:
                continue
        keys = sorted({_text(n.child_by_field_name("field")) for n in _walk(value) if n.type == "field_expression"
                       and n.parent.type != "call_expression"})
        if not keys:
            continue
        expression = " ".join(_text(value).split())
        by = re.match(r"(\w+)\(&\w+\.(\w+),\s*(\d{1,4}),", expression)
        if by and len(writes.get(by[2], [])) == 1:
            line, key, amount = writes[by[2]][0]
            yield _step("calculation", path, line, f"{by[2]} ← sum {amount} by {key}", "inferred"), [key, amount]
            expression = f"{by[1]} {by[3]} from {by[2]}"
        # Restrict displayed arithmetic to identifiers, small constants and simple operators.
        if not re.fullmatch(r"[\w. ()+*/-]{1,105}", expression) or re.search(r"\d{9}|//|/\*", expression):
            expression = ", ".join(keys)
        yield _step("calculation", path, _line(node), f"{_text(field)} ← {expression}", "inferred"), keys


def _sql(source, file, keys):
    # Parse projection expressions independently. Embedded SQL may contain unresolved macros.
    lines = source.read(file).decode("utf8", "replace").splitlines()
    return _projection(file, lines, keys)


def _projection(file, lines, keys, offset=0):
    aliases, tables, ctes, clauses = {}, {}, set(), []
    for line, raw in enumerate(lines, 1):
        text = raw.strip().rstrip(",")
        if not text or text.startswith(("--", "/*", "*")):
            continue
        # Keep predicates and their literals private. Cite the clause and its location.
        if clause := re.match(r"(PREWHERE|WHERE|GROUP BY|HAVING|ORDER BY|LIMIT)\s+(.+)", text, re.I):
            label = clause[1].upper()
            if label in ("GROUP BY", "LIMIT") and re.fullmatch(r"[a-zA-Z_][\w, ()]{0,100}", clause[2]):
                label += " " + clause[2]
            clauses.append(_step("clause", file, line, label, "inferred"))
        if re.match(r"SELECT\s+", text, re.I) and re.search(r"\sFROM\s", text, re.I):
            try:
                statement = sqlglot.parse_one(text, dialect="clickhouse")
            except (sqlglot.errors.SqlglotError, RecursionError):
                continue
            if isinstance(statement, exp.Select):
                for item in statement.expressions:
                    if isinstance(item, exp.Alias) and re.fullmatch(r"\w+", item.alias):
                        aliases.setdefault(item.alias, (line, item.this.sql(dialect="clickhouse")))
                for table in statement.find_all(exp.Table):
                    if re.fullmatch(r"\w+", table.name):
                        tables.setdefault(table.name, line)
                continue
        if match := re.match(r"(?:WITH\s+)?(\w+)\s+AS\s*\(", text, re.I):
            ctes.add(match[1])
        if match := re.match(r"(?:FROM|JOIN)\s+([\w.]+)\b", text, re.I):
            tables.setdefault(match[1], line)
        if match := re.fullmatch(r"(.+?)\s+AS\s+(\w+)", text, re.I):
            expr = re.sub(r"^SELECT\s+", "", match[1], flags=re.I)
            if not re.match(r"\w+\s*,", expr):
                aliases[match[2]] = (line, expr)
    # Inner CTEs may compute the same alias in several queries. Only a projected
    # value can cross the SQL boundary into the response.
    selects = [i for i, raw in enumerate(lines) if re.match(r"^SELECT\b", raw, re.I)]
    if selects:
        start = selects[-1]
        projection = re.split(r"\bFROM\b", "\n".join(lines[start:]), 1, flags=re.I)[0]
        direct = {name.strip() for name in projection[6:].split(",") if re.fullmatch(r"\w+", name.strip())}
        aliases = {name: pair for name, pair in aliases.items() if pair[0] > start or name in direct}
    hits = set(keys).intersection(aliases)
    if not hits:
        return []
    rows = []
    for key in sorted(hits):
        line, expr = aliases[key]
        try:
            parsed = sqlglot.parse_one(expr, dialect="clickhouse")
        except (sqlglot.errors.SqlglotError, RecursionError):
            continue
        cols = sorted({c.name for c in parsed.find_all(exp.Column) if re.fullmatch(r"\w+", c.name)})
        fn = re.match(r"(\w+)\s*\(", expr)
        label = key
        if re.fullmatch(r"[\w. ()+*/-]{1,120}", expr) and not re.search(r"\d{9}|//|/\*|--", expr):
            label += f" ← {expr}"
        elif fn:
            label += f" ← {fn[1]}" + (" using " + ", ".join(cols) if cols else "")
            if re.search(r"\bOVER\s*\(", expr, re.I):
                label += " over window"
        rows.append(_step("column", file, line, label, "inferred"))
    if not rows:
        return []
    rows.extend(clauses)
    for table, line in tables.items():
        if table not in ctes:
            rows.append(_step("table", file, line, table, "inferred"))
    for row in rows:
        row["line"] += offset
    return rows


def _fragments(source, file, name, sql_file, keys):
    """Follow an included SQL template through its Rust string replacement helpers.

    Only cite named substitutions present in this template and producing a requested
    field. Never expand or serialize SQL strings or data literals.
    """
    template = source.read(sql_file).decode("utf8", "replace")
    owner = source.constants[file, name]
    pending = [(file, owner, [])]
    seen = set()
    while pending:
        path, fn, chain = pending.pop()
        if (path, _line(fn)) in seen:
            continue
        seen.add((path, _line(fn)))
        for edge, (dest, child) in source.calls(path, fn):
            if child.child_by_field_name("parameters") and "str" in _text(child.child_by_field_name("parameters")):
                pending.append((dest, child, [*chain, edge]))
        for call in _walk(fn.child_by_field_name("body")):
            if call.type != "call_expression":
                continue
            sub = re.fullmatch(r"\w+\.replace\(\s*(\w+)\s*,\s*&(\w+)\s*\)", _text(call))
            if not sub:
                continue
            marker = source.constants.get((path, sub[1]))
            fragment = source.constants.get((path, sub[2]))
            if not marker or not fragment:
                continue
            token = re.fullmatch(r'"(\w+)"', _text(marker.child_by_field_name("value")))
            if not token:
                continue
            spot = re.search(r"(?m)^[ \t]*" + re.escape(token[1]) + r"\s*,", template)
            if not spot:
                continue
            body = _text(fragment)
            matched = [m for m in re.finditer(r"\bAS\s+(\w+)\b", body, re.I) if m[1] in keys]
            if not matched:
                continue
            yield _step("include", sql_file, template.count("\n", 0, spot.start()) + 1, token[1])
            yield from chain
            yield _step("function", path, _line(call), sub[1] + " → " + sub[2])
            for m in matched:
                yield _step("column", path, _line(fragment) + body.count("\n", 0, m.start()),
                            m[1] + " ← " + sub[2], "inferred")
            for ref in re.findall(r"\{(\w+)\}", body):
                const = source.constants.get((path, ref))
                if const:
                    inputs = sorted(set(re.findall(r"\b\w+\.\w+\b", _text(const))))
                    if inputs:
                        yield _step("column", path, _line(const), ref + " ← " + ", ".join(inputs), "inferred")


def _disabled(fn, options):
    """Recognize exhaustive Rust option guards with an early return inside an async block."""
    values = dict(item.split("=", 1) for item in options if re.fullmatch(r"\w+=[a-z_]+", item))
    if not values:
        return set()
    body = fn.child_by_field_name("body")
    disabled = set()
    if not body:
        return set()
    for statement in body.named_children:
        if statement.type != "let_declaration":
            continue
        value = _text(statement.child_by_field_name("value"))
        match = re.fullmatch(r"match\s+\w+\.(\w+)\s*\{\s*Some\(\w+::(\w+)\)\s*=>\s*true,\s*"
                             r"None\s*=>\s*\w+\.\w+,\s*Some\(_\)\s*=>\s*false,\s*\}", value)
        if match and match[1] in values and values[match[1]].replace("_", "") != match[2].lower():
            disabled.add(_text(statement.child_by_field_name("pattern")))
    skipped = set()
    for node in _walk(body):
        if node.type == "async_block" and (hit := re.match(r"async\s*\{\s*if\s+!(\w+)\s*\{\s*return\b", _text(node))):
            if hit[1] in disabled:
                skipped.update(n.id for n in _walk(node))
    return skipped


def _response_origin(source, path, fn):
    """Keep a partial citation when we know who built the JSON but not how."""
    body = fn.child_by_field_name("body").named_children
    if not body:
        return []
    result = re.fullmatch(r"Ok\(\s*Json\(\s*(\w+)\s*\)\s*\)", _text(body[-1]))
    if not result:
        return []
    name = result[1]
    for stmt in reversed(body[:-1]):
        if any(n.type == "assignment_expression" and _text(n.child_by_field_name("left")) == name
               for n in _walk(stmt)):
            return []
        if stmt.type != "let_declaration" or _text(stmt.child_by_field_name("pattern")) != name:
            continue
        value = stmt.child_by_field_name("value")
        if _text(value) == name:  # let mut response = response;
            continue
        while value and value.type in ("try_expression", "await_expression"):
            value = value.named_children[0] if value.named_children else None
        if not value or value.type != "call_expression":
            return []
        target = _text(value.child_by_field_name("function"))
        resolved = source.resolve(path, target.split("::"))
        if resolved:
            file, helper = resolved
            return [_step("function", path, _line(value), target, "inferred"),
                    _step("function", file, _line(helper), _text(helper.child_by_field_name("name")), "inferred")]
        break
    return []


def _follow(source, path, handler, fields, options):
    pending = [(path, handler, [])]
    seen, result = set(), []
    while pending:
        file, fn, chain = pending.pop()
        if (file, _line(fn)) in seen:
            continue
        seen.add((file, _line(fn)))
        statements = source.parse(file)[2]
        calls = list(source.calls(file, fn))
        # Mapping helpers can format the rows fetched by their caller.
        calcs = list(_calcs(file, fn, fields))
        for edge, (target, helper) in calls:
            if target == file:
                helper_calcs = list(_calcs(target, helper, fields))
                if helper_calcs:
                    calcs.extend([(edge, []), *helper_calcs])
        if not calcs or not statements:
            pending.extend((target, helper, [*chain, edge]) for edge, (target, helper) in calls)
            continue
        skip = _disabled(fn, options)
        used = {}
        for n in _walk(fn.child_by_field_name("body")):
            if n.type == "identifier" and n.id not in skip and _text(n) in statements:
                used.setdefault(_text(n), _line(n))
        keys = {key for _, names in calcs for key in names}
        links = []
        for name, (sql_file, line) in statements.items():
            if name in used and (rows := _sql(source, sql_file, keys)):
                missing = keys - {s["label"].split()[0] for s in rows if s["kind"] == "column"}
                fragments = list(_fragments(source, file, name, sql_file, missing)) if missing else []
                links.extend([_step("query", file, used[name], name), _step("include", file, line, sql_file.name),
                              *fragments, *rows])
        if not links:
            pending.extend((target, helper, [*chain, edge]) for edge, (target, helper) in calls)
        if links:
            result.extend([*chain, _step("function", file, _line(fn), _text(fn.child_by_field_name("name"))),
                           *(step for step, _ in calcs), *links])
    return result


def trace(root: Path, handler_file: str, handler_line: int, fields: list[str], *, options=(), collection=None, branches=()) -> list[dict]:
    """Return source citations for the matched Rust function and possible SQL data sources."""
    if not handler_file.endswith(".rs"):
        return []
    root = root.resolve()
    path = Path(handler_file)
    indexes = _index.get()
    try:
        if indexes is None:
            source = _Source(root)
        else:
            if root not in indexes:
                indexes[root] = _Source(root)
            source = indexes[root]
        fields = {re.sub(r"(?<!^)([A-Z])", r"_\1", name.split(".")[-1]).lower() for name in fields}
        matches = [fn for group in source.parse(path)[0].values() for fn in group
                   if _line(fn) <= handler_line <= fn.end_point.row + 1]
        if len(matches) != 1:
            return []
        handler = matches[0]
        rows = [_step("handler", path, _line(handler), _text(handler.child_by_field_name("name")))]
        links = _follow(source, path, handler, fields, options)
        if not links:
            links = _response_origin(source, path, handler)
            if links and collection and branches:
                from .rust_aggregate import trace_aggregate
                links.extend(trace_aggregate(source, links[-1], collection, branches, fields))
        rows.extend(links)
        return list({tuple(row.values()): row for row in rows}.values())
    except (OSError, RecursionError, change.ChangeError, sqlglot.errors.SqlglotError):
        return []
