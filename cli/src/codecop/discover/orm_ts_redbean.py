"""RedBean Node reads. find takes a predicate, findAll takes a suffix after 1=1.
Raw SQL methods such as getAll and exec belong to the TypeScript string pass.
"""

from __future__ import annotations

import re

from . import orm_ts as o
from .typescript import call_args, callee, param_index

NAME = "redbean-node"
READS = {"find", "findStream", "findOne", "findAll", "findAllStream", "count", "load"}


class Library:
    name = NAME
    active = True

    def __init__(self, ctx, root, files, stats):
        self.stats = stats

    def wants(self, rel, src, deps):
        return b"redbean-node" in src

    def prepare(self, wanted):
        pass

    def sites(self, f):
        out = []
        engine = o.engine_of(f)
        for call in f.calls:
            method, recv, dotted = callee(call.child_by_field_name("function"))
            if method not in READS or recv is None or recv.type != "identifier":
                continue
            name = o.txt(recv)
            if f.imports.get(name) != (NAME, "R"):
                continue
            if any(param_index(scope, name) is not None or f._assigns(scope).get(name) for scope in f._scopes(call)):
                continue
            args = call_args(call)
            self.stats.see(NAME, f.test)
            line = call.start_point[0] + 1
            table = o.string_value(f.const_value(args[0], call)) if args else None
            if not table or not re.fullmatch(r"[A-Za-z_]\w*", table):
                self.stats.miss(NAME, f.test, "table name is not a static identifier", f.rel, line)
                continue
            clause = o.string_value(f.const_value(args[1], call)) if len(args) > 1 else ""
            if method == "load":
                clause = "id = ?" if len(args) > 1 else None
            if clause is None or "??" in clause:
                self.stats.miss(NAME, f.test, "query clause or identifier depends on runtime values", f.rel, line)
                continue
            if method in ("findAll", "findAllStream"):
                clause = "1=1 " + clause
            first = method in ("findOne", "load")
            if method == "count":
                if len(args) > 3 and o.txt(args[3]) not in ("true", "false"):
                    self.stats.miss(NAME, f.test, "count limit is dynamic", f.rel, line)
                    continue
                first = len(args) < 4 or o.txt(args[3]) == "true"
            projection = "COUNT(*)" if method == "count" else "*"
            sql = f"SELECT {'TOP 1 ' if first and engine == 'mssql' else ''}{projection} FROM {o.quote(engine, table)}"
            if clause.strip():
                sql += " WHERE " + clause.strip()
            if first and engine != "mssql":
                sql += " LIMIT 1"
            out.append(o.make_site(f, call, dotted, engine, sql, call, library=NAME, table=table, operation="select"))
            self.stats.ok(NAME, f.test, 1)
        return out
