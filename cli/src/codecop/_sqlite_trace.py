"""Isolated in-memory sqlite-utils tracer. Input contains only type tags and checked identifiers."""
import json
import sys


def trace(plans):
    # sqlite-utils normally imports all installed entry points, even with execute_plugins=False.
    sys._called_from_test = True
    from sqlite_utils import Database
    from sqlite_utils.db import NotFoundError

    types = {"int": int, "str": str, "bytes": bytes, "float": float, "bool": bool}
    samples = {"int": 1, "str": "x", "bytes": b"x", "float": 1.5, "bool": True}
    statements = []
    # The library traces attempted SQL before preparation. The SQLite callback confirms
    # execution, excluding failed attempts that caused alter=True to add a column.
    pending = None

    def prepare(query, args):
        nonlocal pending
        pending = query if args else None

    def executed(expanded):
        if pending and expanded.split(None, 1)[0].lower() == pending.split(None, 1)[0].lower():
            statements.append(pending)

    db = Database(memory=True, execute_plugins=False, tracer=prepare)
    db.conn.set_trace_callback(executed)
    ddl, sql, declared = {}, {}, {}
    for table, method, cols, opts, _ in plans:
        if method == "create":
            if declared.setdefault(table, (cols, opts)) != (cols, opts):
                declared[table] = None

    # Create parent tables before children. Read after implicit table creation from inserts.
    def order(item):
        _, (_, method, _, opts, _) = item
        return method == "get", bool(opts.get("foreign_keys")), method != "create"

    def attempt(index):
        name, method, cols, opts, arity = plans[index]
        if name in declared:
            if not declared[name]:
                return
            if method != "create" and name not in ddl:
                return True
        try:
            table = db[name]
            if method == "create":
                if not cols or name in ddl:
                    return
                table.create({k: types[t] for k, t in cols.items()}, **opts)
            elif method == "get":
                if name not in ddl:
                    return True
                if len(table.pks or ["rowid"]) != arity:
                    return
                statements.clear()
                try:
                    table.get([1] * arity)
                except NotFoundError:
                    pass
                if len(statements) == 1 and statements[0].lower().startswith("select "):
                    sql[index] = statements[0]
                return
            else:
                # A declared column is stronger type evidence than a placeholder
                # value inferred from a function parameter or an external payload.
                schema = declared[name][0] if name in declared else {}
                row = {k: samples[schema.get(k, t)] for k, t in cols.items()}
                if "columns" in opts:
                    opts = {**opts, "columns": {k: types[t] for k, t in opts["columns"].items()}}
                statements.clear()
                if method == "insert":
                    table.insert(row, **opts)
                elif method == "upsert":
                    table.upsert(row, **opts)
                elif method == "insert_all":
                    table.insert_all([row], **opts)
                elif method == "upsert_all":
                    table.upsert_all([row], **opts)
                writes = [q for q in statements if not q.lower().startswith("select ")]
                if len(writes) == 1 and writes[0].startswith("INSERT "):
                    sql[index] = writes[0]
                elif len(writes) == 2 and writes[0].startswith("INSERT OR IGNORE ") and writes[1].startswith("UPDATE "):
                    sql[index] = writes
            if name not in ddl or (opts.get("alter") and ddl[name][0] != table.schema):
                ddl[name] = (table.schema, index)
        except Exception:
            # A referenced table may have been declared after its child.
            return bool(opts.get("foreign_keys"))

    queue = [index for index, _ in sorted(enumerate(plans), key=order)]
    for _ in range(4):
        before = len(ddl)
        queue = [index for index in queue if attempt(index)]
        if not queue or len(ddl) == before:
            break
    return ddl, sql


if __name__ == "__main__":
    print(json.dumps(trace(json.load(sys.stdin))))
