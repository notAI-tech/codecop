"""Named queries in Go projects: SQL kept in .sql files and reached from code by name.

Two shapes are linked, so one statement is one site that has both its SQL and its callers:

- sqlc: `-- name: ListUsers :many` in a .sql file is compiled into a Go method that sends the same statement
  (rewritten: `sqlc.arg(x)` becomes `$1`, `*` becomes the column list). The generated method is the call site;
  the statement in the .sql file is the same query and is not reported a second time. The Go site carries
  `named_query: {tool, name, file, line}` pointing at the source statement.
- goyesql (`-- name: get-subscriber` blocks, loaded into a struct whose fields are tagged `query:"get-subscriber"`):
  every use of such a field (`q.GetSubscriber.Get(&out, id)`, `fmt.Sprintf(q.QuerySubscribers, cond)`) is a call
  site with the statement from the file.
"""

from __future__ import annotations

import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from tree_sitter import Node, Query, QueryCursor

from .base import RawSite, is_test_path, read_text, trim
from .go import FUNC_DECL, LANG, _txt

NAME_LINE = re.compile(r"^\s*--\s*name:\s*([\w.-]+)[ \t]*(?::(\w+))?[^\n]*$", re.M)
SQLC_HEAD = re.compile(r"^\s*--\s*name:\s*(\w+)\s+:(\w+)")
SKIP_DIRS = {".git", "node_modules", "vendor", "target", "dist", "build", ".venv", "venv"}
SELECTORS = Query(LANG, "(selector_expression field: (field_identifier) @f)")
VERB = re.compile(r"%(?:\[\d+\])?[svd](?![A-Za-z%])")
HOLDER = re.compile(r"(?i)(?:^|\.)(q|qs|queries|stmts?|statements)$")

LAST: dict = {"goyesql": {}}


@dataclass
class NamedSite(RawSite):
    named_query: dict | None = None


def leading_name(sql: str) -> tuple[str, str] | None:
    """(name, kind) from a `-- name:` line in the comment lines a statement starts with."""
    for line in sql.split("\n"):
        text = line.strip()
        if not text:
            continue
        if not text.startswith("--"):
            return None
        m = NAME_LINE.match(text)
        if m:
            return m.group(1), m.group(2) or ""
    return None


# ---------------------------------------------------------------------------------------- goyesql

def _sql_files(root) -> list[str]:
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            if name.endswith(".sql"):
                out.append(os.path.relpath(os.path.join(dirpath, name), root))
    return sorted(out)


def _blocks(text: str) -> list[tuple[str, int, str]]:
    """(name, line, statement) of each `-- name:` block of a goyesql file."""
    marks = list(NAME_LINE.finditer(text))
    out = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        body = text[m.end(): end]
        lines = [ln for ln in body.split("\n") if not re.match(r"\s*--\s*\w+:\s", ln)]      # other tags: `-- raw: 1`
        stmt = "\n".join(lines).strip().rstrip(";").strip()
        if stmt:
            out.append((m.group(1), text.count("\n", 0, m.start()) + 1, stmt))
    return out


def extract(ctx, existing: list[RawSite]) -> list[RawSite]:
    """Call sites for uses of goyesql query fields. An existing site at the same call that could not resolve its
    SQL is replaced."""
    LAST["goyesql"] = {}
    fields: dict[str, tuple[str, str]] = {}          # field name -> (query name, field type)
    owners: set[tuple[str, str]] = set()             # (package directory, struct name) of the structs that hold them
    clash: set[str] = set()
    uses_lib = False
    for gf in ctx.files.values():
        if any("goyesql" in p or p.endswith("/yesql") for p in gf.imports.values()):
            uses_lib = True
        if b'query:"' not in gf.src:
            continue
        text = gf.src.decode("utf-8", "replace")
        for m in re.finditer(r"^\s*(\w+)\s+([\w.*\[\]]+)\s+`[^`\n]*\bquery:\"([^\"]+)\"", text, re.M):
            name, typ, query = m.group(1), m.group(2), m.group(3)
            if name in fields and fields[name][0] != query:
                clash.add(name)
            fields[name] = (query, typ)
            holder = None
            for sm in re.finditer(r"^type\s+(\w+)\s+struct\b", text[: m.start()], re.M):
                holder = sm.group(1)
            if holder:
                owners.add((gf.dir, holder))
    if not uses_lib or not fields:
        return existing
    for name in clash:
        fields.pop(name, None)

    statements: dict[str, list[tuple[str, int, str]]] = defaultdict(list)     # query name -> (file, line, sql)
    for rel in _sql_files(ctx.root):
        text = read_text(ctx.root / rel)
        if text is None or "-- name:" not in text:
            continue
        for name, line, stmt in _blocks(text):
            statements[name].append((rel, line, stmt))

    from .orm_go_types import Types      # the type of `x` in `x.GetSubscriber`: a handler method may share the field's name
    types = Types(ctx)
    out: list[NamedSite] = []
    taken: set[tuple[str, int]] = set()
    stats: Counter = Counter()
    for gf in ctx.files.values():
        if not any(name.encode() in gf.src for name in fields):
            continue
        seen_calls: set[int] = set()
        for fld in QueryCursor(SELECTORS).captures(gf.root).get("f", []):
            name = _txt(fld)
            if name not in fields:
                continue
            sel = fld.parent
            if sel is None or sel.type != "selector_expression":
                continue
            query, ftype = fields[name]
            holder = sel.child_by_field_name("operand")
            if holder is None or (holder.type == "identifier" and _txt(holder) in gf.imports):
                continue
            owner = types.named(types.type_of(gf, holder, sel))
            if owner is not None:
                if owner not in owners:
                    continue                    # a method or field of another type with the same name
            elif not HOLDER.search(_txt(holder)):
                continue                        # type unknown, and the holder is not named like a set of queries
            stats["uses"] += 1
            found = statements.get(query, [])
            app = [f for f in found if not is_test_path(f[0])] or found
            if len(app) != 1:
                stats["not linked: " + ("no statement by that name in a .sql file" if not app else "several statements by that name")] += 1
                continue
            rel, line, stmt = app[0]
            call, method, formatted = _use(sel)
            anchor = call if call is not None else sel
            if anchor.id in seen_calls:
                continue
            seen_calls.add(anchor.id)
            sql = VERB.sub(lambda m: "«" + m.group(0) + "»", stmt) if formatted else stmt
            fn = call.child_by_field_name("function") if call is not None else None
            out.append(NamedSite(
                file=gf.rel, line=anchor.start_point[0] + 1, end_line=anchor.end_point[0] + 1, language="go",
                kind="call" if call is not None else "sql_string", sink=trim(_txt(fn), 80) if fn is not None else "",
                symbol=gf.symbol(anchor), sql=sql, resolution="template" if sql != stmt else "file", expr=trim(_txt(sel)),
                in_loop=gf.in_loop(anchor), engine_hint=gf.file_engine(), is_test=gf.test, known_sink=call is not None and bool(method),
                named_query={"tool": "goyesql", "name": query, "file": rel, "line": line}))
            taken.add((gf.rel, anchor.start_point[0] + 1))
            stats["linked"] += 1
    kept = [s for s in existing if not (s.sql is None and (s.file, s.line) in taken)]
    stats["unresolved_sites_replaced"] = len(existing) - len(kept)
    stats["statements_in_sql_files"] = sum(len(v) for v in statements.values())
    stats["statements_used"] = len({(s.named_query["file"], s.named_query["name"]) for s in out})
    LAST["goyesql"] = dict(stats)
    return kept + out


def _use(sel: Node) -> tuple[Node | None, str, bool]:
    """(the call a query field is used in, the method called on it, whether it goes through fmt.Sprintf)."""
    p = sel.parent
    if p is not None and p.type == "selector_expression" and p.parent is not None and p.parent.type == "call_expression":
        fld = p.child_by_field_name("field")
        return p.parent, _txt(fld) if fld is not None else "", False       # q.GetSubscriber.Get(...)
    formatted = False
    n = sel
    call = None
    while n.parent is not None and n.parent.type not in FUNC_DECL:
        n = n.parent
        if n.type == "call_expression":
            fn = n.child_by_field_name("function")
            text = _txt(fn) if fn is not None else ""
            if text in ("fmt.Sprintf", "strings.ReplaceAll", "strings.Replace", "strings.TrimSpace", "string"):
                formatted = formatted or text == "fmt.Sprintf"
                call = call or n
                continue
            return n, "", formatted
        if n.type in ("block", "statement_list"):
            break
    return call, "", formatted


# ---------------------------------------------------------------------------------------- linking

def link(sites: list[dict]) -> tuple[list[dict], dict]:
    """Drop the .sql statement that a Go call site stands for, and say on the Go site where the statement is
    written. Returns the sites and the counts for the summary."""
    counts: dict = {}
    sql_named: dict[str, list[dict]] = defaultdict(list)
    for s in sites:
        if s["kind"] == "sql_file" and s["sql"] and "name:" in s["sql"][:400]:
            got = leading_name(s["sql"])
            if got:
                sql_named[got[0]].append(s)
    drop: set[int] = set()

    # goyesql: the Go site knows its statement's file and name
    by_file_name = {(s["file"], n): s for n, group in sql_named.items() for s in group}
    for s in sites:
        nq = s.get("named_query")
        if nq and nq.get("tool") == "goyesql":
            hit = by_file_name.get((nq["file"], nq["name"]))
            if hit is not None:
                drop.add(id(hit))

    # sqlc: the generated constant starts with the same `-- name: X :kind` line
    linked = unlinked = 0
    for s in sites:
        if s["language"] != "go" or not s["sql"] or s["kind"] == "sql_file":
            continue
        m = SQLC_HEAD.match(s["sql"])
        if not m:
            continue
        cands = sql_named.get(m.group(1), [])
        if not cands:
            unlinked += 1
            continue
        source = os.path.basename(s["file"])[:-3] if s["file"].endswith(".sql.go") else ""
        same = [c for c in cands if os.path.basename(c["file"]) == source] or cands
        gdir = s["file"].split("/")[:-1]

        def closeness(c: dict) -> int:
            cdir = c["file"].split("/")[:-1]
            n = 0
            while n < min(len(gdir), len(cdir)) and gdir[n] == cdir[n]:
                n += 1
            return n

        best = max(same, key=closeness)
        s["named_query"] = {"tool": "sqlc", "name": m.group(1), "kind": m.group(2), "file": best["file"], "line": best["line"]}
        drop.add(id(best))
        linked += 1
    if linked or unlinked:
        counts["sqlc"] = {"generated_sites_linked": linked, "generated_sites_without_source": unlinked}
    if LAST["goyesql"]:
        counts["goyesql"] = dict(LAST["goyesql"])
    if drop:
        counts["sql_file_statements_merged"] = len(drop)
        sites = [s for s in sites if id(s) not in drop]
    left = sum(1 for group in sql_named.values() for s in group if id(s) not in drop)
    if counts:
        counts["named_statements_without_code_site"] = left
    return sites, counts
