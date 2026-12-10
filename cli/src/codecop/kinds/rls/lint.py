"""Row-level security rules: what in a policy makes the statements it guards read or compute more (no sandbox).

Rules from Supabase's database linter (splinter, github.com/supabase/splinter, PostgreSQL License, Copyright (c) 2024
Supabase), reused where they fit, and CodeCop's own:

  initplan           splinter 0003 auth_rls_initplan: `auth.uid()`, `auth.jwt()`, `auth.role()`, `auth.email()` or
                     `current_setting(...)` in USING / WITH CHECK not written `(select auth.uid())`: evaluated for every row
                     instead of once. Fix: the same policy with each call wrapped (an InitPlan, run once per statement).
  function_initplan  the same for a call to one of the repository's own functions with no argument (`is_admin()`):
                     Supabase's guidance for functions in policies. Fix: `(select is_admin())`.
  subquery_index     CodeCop: a subquery in the policy (`team_id IN (SELECT team_id FROM members WHERE user_id = auth.uid())`,
                     `EXISTS (SELECT 1 FROM members m WHERE m.team_id = t.team_id AND ...)`) filters a table on columns no
                     index of the repository leads with. Fix: that index (splinter 0001 unindexed_foreign_keys is the
                     catalog form of the same gap for foreign keys).
  owner_index        CodeCop: the policy compares a column of the table it guards with the user (`user_id = auth.uid()`) and no
                     index leads with it: every read the policy guards reads the whole table to find the user's rows. Fix:
                     that index.
  recursion          CodeCop, a risk (harm correctness): a policy whose subquery reads the table it guards (not through a
                     SECURITY DEFINER function): PostgreSQL stops every statement on the table with "infinite recursion
                     detected in policy" (42P17); the sandbox says when it saw it.
  per_row_function   CodeCop, noticed: a policy calls a repository function with a column argument (`is_member(org_id)`):
                     it runs per row and cannot be hoisted; a join form is another fix (not measured here).
  permissive         splinter 0006 multiple_permissive_policies, noticed: two or more permissive policies for the same role
                     and command on one table: each is evaluated (ORed) for every row.
  duplicate_index    splinter 0009 duplicate_index, noticed: two indexes of the repository on the same table and columns.
"""

from __future__ import annotations

import re

AUTH_CALL = re.compile(r"\b(auth\s*\.\s*(?:uid|jwt|role|email)\s*\(\s*\)|current_setting\s*\((?:[^()]|\([^()]*\))*\))", re.I)
WRAPPED = re.compile(r"\(\s*select\s+$", re.I)
FUNC_CALL = re.compile(r"(?<![\w.])((?:[A-Za-z_]\w*\.)?[A-Za-z_]\w*)\s*\(", re.I)
SQL_WORDS = {"select", "exists", "in", "any", "all", "coalesce", "nullif", "lower", "upper", "array", "values", "not", "and",
             "or", "cast", "auth", "current_setting", "now", "count", "jsonb_extract_path_text", "row", "greatest", "least"}


def _wrapped(text: str, start: int) -> bool:
    return bool(WRAPPED.search(text[:start]))


def unwrapped_auth(expr: str) -> list[str]:
    return [m.group(1) for m in AUTH_CALL.finditer(expr or "") if not _wrapped(expr, m.start())]


def wrap_auth(expr: str) -> str:
    out, last = [], 0
    for m in AUTH_CALL.finditer(expr or ""):
        if _wrapped(expr, m.start()):
            continue
        out.append(expr[last:m.start()])
        out.append(f"(select {m.group(1)})")
        last = m.end()
    out.append(expr[last:])
    return "".join(out)


def function_calls(expr: str, functions: dict) -> list[tuple[str, str, int, int]]:
    """(name, argument text, start, end) of each call to one of the repository's functions in the expression."""
    out = []
    for m in FUNC_CALL.finditer(expr or ""):
        name = m.group(1)
        bare = name.split(".")[-1].lower()
        if bare in SQL_WORDS or bare not in functions or name.lower().startswith("auth."):
            continue
        depth, i = 1, m.end()
        while i < len(expr) and depth:
            depth += {"(": 1, ")": -1}.get(expr[i], 0)
            i += 1
        out.append((name, expr[m.end():i - 1].strip(), m.start(), i))
    return out


CONSTANT_ARGS = re.compile(r"(?:'[^']*'(?:::\w+)?|\d+|\s|,|\(\s*select\s+auth\.\w+\(\)\s*\)|auth\.\w+\(\))*", re.I)
IN_ANY = re.compile(r"\b(?:any|all)\s*\(\s*$", re.I)


def hoistable(args: str) -> bool:
    """No argument names a column: constants and the auth calls (wrapped or not) only. Such a call can run once."""
    return not args or bool(CONSTANT_ARGS.fullmatch(args))


def wrap_functions(expr: str, functions: dict) -> tuple[str, list[str]]:
    """The expression with each argument-free (or argument-constant) call to a repository function wrapped in a select.
    The sole argument of `= ANY (...)` becomes `ARRAY(SELECT unnest(f()))`: `ANY ((select f()))` would read as ANY over a
    subquery's rows (one array row: "uuid = uuid[]")."""
    done, out, last = [], [], 0
    for name, args, s, e in function_calls(expr, functions):
        if _wrapped(expr, s) or not hoistable(args):
            continue
        out.append(expr[last:s])
        any_arg = IN_ANY.search(expr[:s]) and re.match(r"\s*\)", expr[e:])
        out.append(f"ARRAY(SELECT unnest({expr[s:e]}))" if any_arg else f"(select {expr[s:e]})")
        last = e
        done.append(name)
    out.append(expr[last:])
    return "".join(out), done


def per_row_calls(expr: str, functions: dict) -> list[str]:
    return [n for n, args, s, _e in function_calls(expr, functions) if not _wrapped(expr, s) and not hoistable(args)]


def rewrite_policy(p, using: str, check: str, on: str = "") -> str:
    """CREATE POLICY with the new expressions, everything else as written."""
    roles = ", ".join(p.roles)
    sql = f'CREATE POLICY "{p.name}" ON {on or _q(p.table)} AS {"PERMISSIVE" if p.permissive else "RESTRICTIVE"} FOR {p.command} TO {roles}'
    if using:
        sql += f" USING ({using})"
    if check:
        sql += f" WITH CHECK ({check})"
    return sql


def _q(name: str) -> str:
    return ".".join('"' + x + '"' for x in name.split("."))


def _on(project, table: str) -> str:
    """The table as its CREATE TABLE spells it (a quoted mixed-case name stays mixed case)."""
    t = project.table(table)
    name = t.name.replace('"', "") if t is not None else table
    return _q(name if "." in name else f"{_qualify(table).split('.')[0]}.{name}")


# ---- what the policy's predicates filter on --------------------------------------------------------------------------

def predicates(expr: str, table: str, columns_of) -> dict:
    """{top: [columns of the guarded table compared with the user or a constant],
        subqueries: [{table, columns: [filtered columns], user_column}]} from the policy's expression (sqlglot)."""
    import sqlglot
    from sqlglot import exp
    out = {"top": [], "subqueries": []}
    try:
        tree = sqlglot.parse_one(f"SELECT 1 FROM {_q(table)} WHERE {expr}", read="postgres")
    except Exception:       # noqa: BLE001 -- an expression sqlglot cannot read is left to the text rules
        return out
    where = tree.args.get("where")
    if where is None:
        return out
    guarded = table.split(".")[-1]
    own = set(columns_of(table) or [])

    def is_user(e) -> bool:
        t = e.sql(dialect="postgres").lower()
        return bool(re.search(r"auth\.(uid|jwt|email)\(\)|current_setting\(", t))

    def eq_columns(node, alias: str, cols: set, outer: str = "") -> tuple[list, str]:
        found, user_col = [], ""
        for eq in node.find_all(exp.EQ, exp.In):
            if isinstance(eq, exp.In):
                c = eq.this
                if isinstance(c, exp.Column) and (not c.table or c.table == alias) and c.name in cols:
                    found.append(c.name)
                continue
            left, right = eq.this, eq.expression
            for a, b in ((left, right), (right, left)):
                if isinstance(a, exp.Column) and (not a.table or a.table == alias) and a.name in cols:
                    if is_user(b) or isinstance(b, (exp.Literal, exp.Column)):
                        found.append(a.name)
                        if is_user(b):
                            user_col = a.name
        return list(dict.fromkeys(found)), user_col

    # subqueries first: their columns are not the guarded table's
    subs = list(where.find_all(exp.Select))
    for sel in subs:
        src = sel.args.get("from") or sel.args.get("from_")
        t = src.this if src is not None else None
        if not isinstance(t, exp.Table):
            continue
        name = (t.db + "." if t.db else "") + t.name
        alias = t.alias_or_name
        cols = set(columns_of(name) or [])
        w = sel.args.get("where")
        if w is None or not cols:
            continue
        found, user_col = eq_columns(w, alias, cols)
        if found:
            out["subqueries"].append({"table": name, "columns": found, "user_column": user_col})
    # the guarded table's own comparisons: with the subqueries taken out
    top = where.copy()
    for sel in list(top.find_all(exp.Select)):
        if sel.args.get("from") is not None or sel.args.get("from_") is not None:
            sel.replace(exp.Literal.number(1))
    found, user_col = eq_columns(top, guarded, own)
    out["top"] = [c for c in found if c == user_col] or []
    out["top_user"] = user_col
    return out


def index_leads(indexes, columns: list[str]) -> bool:
    """Does an index lead with one of the columns (its first column)?"""
    for ix in indexes:
        cols = [c.column for c in ix.columns]
        if cols and cols[0] and cols[0] in columns:
            return True
    return False


def rules(project, site_of) -> list[dict]:
    """Candidates for every policy of the project: [{rule, policy, table, fix: {change, before, after}, ...}]."""
    fns = {k: f for k, f in project.functions.items()}
    out = []

    def cols(name: str) -> list[str]:
        t = project.table(name)
        return list(t.columns) if t is not None else []

    for (table, _name), p in sorted(project.policies.items()):
        base = site_of(p)
        using, check = p.using, p.check
        on = _on(project, p.table)
        auth = unwrapped_auth(using) + unwrapped_auth(check)
        if auth:
            u2, c2 = wrap_auth(using), wrap_auth(check)
            out.append({**base, "rule": "initplan", "calls": sorted(set(re.sub(r"\s+", "", a).lower()[:40] for a in auth)),
                        "fix": {"change": "rewrite_policy", "before": p.sql, "after": rewrite_policy(p, u2, c2, on)},
                        "fix_sql": [f'DROP POLICY "{p.name}" ON {on}', rewrite_policy(p, u2, c2, on)], "lint": "splinter 0003 auth_rls_initplan"})
        u3, wrapped_u = wrap_functions(using, fns)
        c3, wrapped_c = wrap_functions(check, fns)
        if wrapped_u or wrapped_c:
            u3, c3 = wrap_auth(u3), wrap_auth(c3)
            out.append({**base, "rule": "function_initplan", "calls": sorted(set(wrapped_u + wrapped_c)),
                        "fix": {"change": "rewrite_policy", "before": p.sql, "after": rewrite_policy(p, u3, c3, on)},
                        "fix_sql": [f'DROP POLICY "{p.name}" ON {on}', rewrite_policy(p, u3, c3, on)],
                        "lint": "Supabase RLS guidance: wrap functions in select"})
        per_row = per_row_calls(using, fns) + per_row_calls(check, fns)
        if per_row:
            out.append({**base, "rule": "per_row_function", "calls": sorted(set(per_row))})
        for e in (using, check):
            if e and any(norm_t(sq) == p.table for sq in subquery_tables(e)):
                out.append({**base, "rule": "recursion"})
                break
        expr = " AND ".join(x for x in (using,) if x) or ""
        if expr:
            pr = predicates(expr, p.table, cols)
            for sq in pr["subqueries"]:
                ixs = project.indexes_on(sq["table"])
                if not index_leads(ixs, sq["columns"]):
                    lead = [sq["user_column"]] if sq["user_column"] else []
                    lead += [c for c in sq["columns"] if c not in lead][:2 - len(lead)]
                    ddl = f"CREATE INDEX ON {_on(project, sq['table'])} ({', '.join(chr(34) + c + chr(34) for c in lead)})"
                    out.append({**base, "rule": "subquery_index", "index_table": _qualify(sq["table"]), "index_columns": lead,
                                "fix": {"change": "add_index", "before": "", "after": ddl}, "fix_sql": [ddl]})
            if pr["top"] and not index_leads(project.indexes_on(p.table), pr["top"]):
                ddl = f"CREATE INDEX ON {on} (\"{pr['top'][0]}\")"
                out.append({**base, "rule": "owner_index", "index_table": p.table, "index_columns": pr["top"][:1],
                            "fix": {"change": "add_index", "before": "", "after": ddl}, "fix_sql": [ddl]})
    # permissive policies per table, role and command
    groups: dict = {}
    for p in project.policies.values():
        if not p.permissive:
            continue
        cmds = ["SELECT", "INSERT", "UPDATE", "DELETE"] if p.command == "ALL" else [p.command]
        for role in p.roles:
            for c in cmds:
                groups.setdefault((p.table, role, c), []).append(p)
    seen = set()
    for (table, role, cmd), ps in sorted(groups.items()):
        if len(ps) > 1:
            key = (table, tuple(sorted(x.name for x in ps)))
            if key in seen:
                continue
            seen.add(key)
            out.append({**site_of(ps[0]), "rule": "permissive", "policies": [x.name for x in ps], "role": role, "command": cmd,
                        "lint": "splinter 0006 multiple_permissive_policies"})
    # duplicate indexes
    by_key: dict = {}
    for ix in project.indexes.values():
        k = (ix.table.split(".")[-1], tuple(c.text for c in ix.columns), ix.method, ix.where, ix.unique)
        by_key.setdefault(k, []).append(ix)
    for k, ixs in by_key.items():
        names = sorted({i.name for i in ixs})
        if len(names) > 1:
            at = project.index_at.get(names[-1], "")
            if not at:
                continue
            f, _, ln = at.rpartition(":")
            out.append({"file": f, "line": int(ln or 0), "symbol": names[-1], "table": _qualify(k[0]), "rule": "duplicate_index",
                        "indexes": names, "lint": "splinter 0009 duplicate_index"})
    return out


def _qualify(name: str) -> str:
    return name if "." in name else f"public.{name}"


def subquery_tables(expr: str) -> list[str]:
    import sqlglot
    from sqlglot import exp
    try:
        tree = sqlglot.parse_one(f"SELECT 1 WHERE {expr}", read="postgres")
    except Exception:       # noqa: BLE001
        return []
    return [(t.db + "." if t.db else "") + t.name for t in tree.find_all(exp.Table)]


def norm_t(name: str) -> str:
    name = name.replace('"', "").lower()
    return name if "." in name else f"public.{name}"
