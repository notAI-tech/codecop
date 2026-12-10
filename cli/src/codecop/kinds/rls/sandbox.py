"""The row-level security sandbox: one table and what its policies read, built from the repository's SQL in a fresh
database of the transaction kind's PostgreSQL container (kinds/transaction/sandbox.py), filled with generated rows, and
the statements that read it measured as Supabase runs them: in a transaction, `SET LOCAL ROLE authenticated` and
`set_config('request.jwt.claims', '{"sub": <uid>, "role": "authenticated"}', true)`, the preamble PostgREST sends
(PostgREST Query/PreQuery.hs). Nothing of the repository runs except its DDL (tables, types, the functions its policies
call, the policies) inside the throwaway server.

Stubbed, the minimum Supabase's own schemas give: the roles anon, authenticated, service_role; `auth.users` (id and the
columns policies commonly read); `auth.uid()`, `auth.jwt()`, `auth.role()`, `auth.email()` as Supabase defines them
(current_setting('request.jwt.claims') read as JSON); `storage.objects` / `storage.buckets` when a policy names them.

Generated rows: users `auth.users` (setting `users`); a column the policies compare with `auth.uid()` and a key that
references the users take a user's id (round robin: every user owns about rows/users rows); a key that references another
built table takes one of its keys; a column a policy compares with a literal holds that literal on one row in ten; the
rest by type. The user the statements run as is the first user.
"""

from __future__ import annotations

import json
import re
import statistics
import time
import dataclasses
from collections import Counter

from ...discover.supabase_sql import norm

AUTH_SQL = [
    "CREATE SCHEMA IF NOT EXISTS auth",
    "CREATE SCHEMA IF NOT EXISTS extensions",
    "CREATE TABLE IF NOT EXISTS auth.users (id uuid PRIMARY KEY, email text, phone text, role text DEFAULT 'authenticated', "
    "raw_user_meta_data jsonb DEFAULT '{}'::jsonb, raw_app_meta_data jsonb DEFAULT '{}'::jsonb, created_at timestamptz DEFAULT now(), "
    "is_anonymous boolean DEFAULT false)",
    "CREATE OR REPLACE FUNCTION auth.uid() RETURNS uuid LANGUAGE sql STABLE AS $$ SELECT coalesce(nullif(current_setting('request.jwt.claim.sub', "
    "true), ''), (nullif(current_setting('request.jwt.claims', true), '')::jsonb ->> 'sub'))::uuid $$",
    "CREATE OR REPLACE FUNCTION auth.role() RETURNS text LANGUAGE sql STABLE AS $$ SELECT coalesce(nullif(current_setting('request.jwt.claim.role', "
    "true), ''), (nullif(current_setting('request.jwt.claims', true), '')::jsonb ->> 'role'))::text $$",
    "CREATE OR REPLACE FUNCTION auth.email() RETURNS text LANGUAGE sql STABLE AS $$ SELECT coalesce(nullif(current_setting('request.jwt.claim.email', "
    "true), ''), (nullif(current_setting('request.jwt.claims', true), '')::jsonb ->> 'email'))::text $$",
    "CREATE OR REPLACE FUNCTION auth.jwt() RETURNS jsonb LANGUAGE sql STABLE AS $$ SELECT coalesce(nullif(current_setting('request.jwt.claim', true), ''), "
    "nullif(current_setting('request.jwt.claims', true), ''))::jsonb $$",
]
STORAGE_SQL = [
    "CREATE SCHEMA IF NOT EXISTS storage",
    "CREATE TABLE IF NOT EXISTS storage.buckets (id text PRIMARY KEY, name text, owner uuid, public boolean DEFAULT false)",
    "CREATE TABLE IF NOT EXISTS storage.objects (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), bucket_id text, name text, owner uuid, "
    "metadata jsonb, created_at timestamptz DEFAULT now())",
    "CREATE OR REPLACE FUNCTION storage.foldername(name text) RETURNS text[] LANGUAGE sql IMMUTABLE AS $$ SELECT string_to_array(name, '/') $$",
]
ROLES = ["anon", "authenticated", "service_role"]
KNOWN_TYPE = re.compile(r"^(?:small|big)?int(?:eger|[248])?\b|^(?:big|small)?serial\b|^uuid\b|^text\b|^(?:character\s+)?varying|^varchar|^char|"
                        r"^character\b|^bool(?:ean)?\b|^timestamp|^date\b|^time\b|^interval\b|^jsonb?\b|^numeric|^decimal|^real\b|^double|"
                        r"^float|^bytea\b|^inet\b|^cidr\b|^tsvector\b|^money\b|^citext\b|^vector\b", re.I)


class BuildError(Exception):
    pass


class OverTime(Exception):
    """The kind's sandbox time (`max_seconds`) ran out before the next run: what is not measured is not judged."""


def q(name: str) -> str:
    return ".".join('"' + p.replace('"', "") + '"' for p in name.split("."))


def family(t: str) -> str:
    t = (t or "").lower().strip()
    if t.endswith("[]") or t.startswith("_") or "array" in t:
        return "array"
    for fam, pat in (("uuid", r"^uuid"), ("int", r"^(?:tiny|small|medium|big)?int|^(?:small|big)?serial"), ("bool", r"^bool"), ("time", r"^timestamp"), ("date", r"^date"),
                     ("json", r"^json"), ("num", r"numeric|decimal|real|double|float|money"), ("tsv", r"tsvector"),
                     ("bytes", r"bytea"), ("inet", r"inet|cidr"), ("clock", r"^time\b"), ("interval", r"^interval")):
        if re.search(pat, t):
            return fam
    return "text"


REF = re.compile(r"\b(?:from|join)\s+((?:\"?\w+\"?\.)?\"?\w+\"?)", re.I)
BODY = re.compile(r"\$(\w*)\$(.*?)\$\1\$", re.S)
USER_CMP = r"(?:\(\s*select\s+)?auth\.uid\(\)"


def with_inferred(project, inventory: dict | None = None):
    """A copy of the project with a definition for each table its policies, the functions they call or the application's
    Supabase reads name that no SQL file creates (made in the dashboard, or by another service): the columns those texts
    name (sqlglot scopes), typed from a foreign key that references it, a comparison with `auth.uid()` (uuid), what the
    column is compared with, else its name (`id` and `*_id`: uuid, Supabase's key type; the rest text). `inferred` maps
    each such table to how many texts named it. The loaded project is shared (cached): it is not changed."""
    import copy
    from ... import usageschema as U
    from ...engines.pg_ddl import Index, IndexColumn, PgTable
    texts: list[tuple[str, set]] = []          # (statement, names local to it: a function's arguments and variables)
    for (t, _n), pol in project.policies.items():
        for expr in (pol.using, pol.check):
            if expr:
                texts.append((f"SELECT 1 FROM {q(t)} WHERE {expr}", set()))
    for f in project.functions.values():
        local = {a.lower() for a, _t in f.args} | {"new", "old"}
        for m in BODY.finditer(f.sql):
            local |= {v.lower() for v in re.findall(r"^\s*(\w+)\s+[\w.]+(?:\[\])?\s*(?::=[^;]*)?;", m.group(2), re.M)}
            for part in m.group(2).split(";"):
                st = re.search(r"\b(select|update|delete\s+from)\b.*", part, re.I | re.S)
                if st:
                    texts.append((re.sub(r"\binto\s+(?:strict\s+)?\w+(?:\s*,\s*\w+)*\s+(?=from\b)", "", st.group(0), flags=re.I), local))
    for s in (inventory or {}).get("call_sites") or []:
        if (s.get("orm") or {}).get("library") in ("supabase", "supabase_py") and s.get("sql") and not s.get("is_test"):
            # PostgREST names columns schema.table.column: sqlglot scopes read table.column
            texts.append((re.sub(r'"\w+"\.("\w+"\."\w+")', r"\1", re.sub(r"«[^»]*»", "NULL", s["sql"])), set()))
    # the tables a sandbox builds: those with policies, those policies read, those the functions they call read
    wanted = {t for (t, _n) in project.policies}
    fns, work = set(), [f"{p.using} {p.check}" for p in project.policies.values()]
    while work:
        text = work.pop()
        wanted |= {norm(m.group(1)) for m in REF.finditer(text)}
        for m in re.finditer(r"(?<![\w])(?:\w+\.)?(\w+)\s*\(", text):
            f = m.group(1).lower()
            if f in project.functions and f not in fns:
                fns.add(f)
                work.append(project.functions[f].sql)
    missing: dict[str, dict] = {t: {"cols": {}, "texts": 0} for t in sorted(wanted)
                                if project.table(t) is None and not t.startswith(("auth.", "storage.", "pg_", "information_schema."))}
    by_bare = {k.split(".")[-1]: k for k in missing}
    lacking: dict[str, dict[str, str]] = {}      # a defined table -> columns a policy or statement reads that it lacks
    hints: dict[str, list] = {}
    for text, local in texts:
        used = U.columns_used(text, "postgres") or {}
        hit = False
        for bare, cols in used.items():
            key = by_bare.get(bare.lower())
            tab = project.table(bare) if not key and not local else None
            if tab is not None:
                have = {c.lower() for c in tab.columns}
                for c in cols:
                    if re.fullmatch(r"\w+", c) and c.lower() not in have and c.lower() not in ("public", "auth", "storage"):
                        lacking.setdefault(norm(tab.name if "." in tab.name else bare), {}).setdefault(c, "")
                        hit = True
            if key:
                hit = True
                for c in cols:
                    if re.fullmatch(r"\w+", c) and c.lower() not in local | {"public", "auth", "storage", "extensions"}:
                        missing[key]["cols"].setdefault(c, "")
        if hit:
            for c, h in U.hints_of(text).items():
                hints.setdefault(c, []).extend(h)
            for key in [*missing.values(), *({"cols": v} for v in lacking.values())]:
                for c in key["cols"]:
                    if re.search(rf"\b{c}\s*=\s*{USER_CMP}|auth\.uid\(\)\s*\)?\s*=\s*(?:\w+\.)?\"?{c}\b", text, re.I):
                        key["cols"][c] = "uuid"
        for key, e in missing.items():
            if re.search(rf"\b{re.escape(key.split('.')[-1])}\b", text, re.I):
                e["texts"] += 1
    for fk in project.fks:
        key = norm(fk["parent"])
        if key in missing:
            child = project.table(fk["table"])
            for pc, cc in zip(fk.get("parent_columns") or ["id"], fk["columns"]):
                typ = (child.columns.get(cc) if child is not None else "") or ""
                missing[key]["cols"][pc] = re.split(r"\s+(?:NOT|NULL|DEFAULT|REFERENCES|PRIMARY|UNIQUE)\b", typ, flags=re.I)[0].strip() or \
                    missing[key]["cols"].get(pc, "")
    if not missing and not lacking:
        return project, {}
    out = copy.copy(project)
    out.tables = dict(project.tables)
    inferred = {}

    def typed(named: dict) -> dict:
        cols = {}
        for c, typ in named.items():
            if not typ:
                h = hints.get(c.lower())
                typ = U.pg_type(U._type_of(c, Counter(h))) if h else (
                    "uuid" if re.fullmatch(r"id|\w+_id", c, re.I) else U.pg_type(U._type_of(c, None)))
            cols[c] = typ
        return cols

    out.completed = {}
    for key, named in lacking.items():
        tab = project.table(key)
        k = next((x for x, t in project.tables.items() if t is tab), key)
        out.tables[k] = dataclasses.replace(tab, columns={**tab.columns, **typed(named)})
        out.completed[k] = sorted(named)
    for key, e in missing.items():
        cols = typed(e["cols"])
        if not cols:
            continue
        name = key if key.split(".")[0] != "public" else key.split(".")[-1]
        tab = PgTable(name=name, columns=cols)
        if "id" in cols:
            tab.indexes.append(Index(name=f"{key.split('.')[-1]}_pkey", table=name, unique=True, primary=True,
                                     columns=[IndexColumn(text="id", column="id")]))
        out.tables[key] = tab
        inferred[key] = e["texts"]
    out.inferred = inferred
    return out, inferred


class Plan:
    """What one environment holds: tables (schema.table), their row counts, the functions and policies to create."""

    def __init__(self, project, guarded: str, settings: dict, extra: set[str] | None = None):
        self.p, self.guarded, self.st = project, norm(guarded), settings
        self.extra = {norm(self.p.table(t).name) for t in (extra or set()) if self.p.table(t) is not None}
        self.tables: list[str] = []
        self.functions: list[str] = []
        self.user_tables: set[str] = set()
        self.owner_cols: dict[str, set[str]] = {}
        self.literals: dict[tuple[str, str], list[str]] = {}
        self._collect()

    def _names_in(self, text: str) -> set[str]:
        out = set()
        for m in re.finditer(r"\b(?:from|join)\s+((?:\"?\w+\"?\.)?\"?\w+\"?)", text or "", re.I):
            name = norm(m.group(1))
            if self.p.table(name) is not None or name.startswith(("auth.", "storage.")):
                out.add(name if self.p.table(name) is None else norm(self.p.table(name).name))
        return out

    def _functions_in(self, text: str) -> set[str]:
        out = set()
        for m in re.finditer(r"(?<![\w])((?:\w+\.)?(\w+))\s*\(", text or ""):
            bare = m.group(2).lower()
            if bare in self.p.functions and not m.group(1).lower().startswith("auth."):
                out.add(bare)
        return out

    def policies(self, table: str) -> list:
        return [p for (t, _n), p in self.p.policies.items() if t == norm(table)]

    def _collect(self) -> None:
        tables, fns = {self.guarded} | self.extra, set()
        queue = [self.guarded] + sorted(self.extra)
        seen_fn: set[str] = set()
        while queue and len(tables) <= int(self.st["max_tables_per_env"]):
            t = queue.pop()
            for pol in self.policies(t):
                text = f"{pol.using} {pol.check}"
                for n in self._names_in(text):
                    if n not in tables:
                        tables.add(n)
                        queue.append(n)
                for f in self._functions_in(text):
                    fns.add(f)
        # functions' bodies: the tables and functions they read
        work = list(fns)
        while work:
            f = work.pop()
            if f in seen_fn:
                continue
            seen_fn.add(f)
            body = self.p.functions[f].sql
            tables |= self._names_in(body)
            for g in self._functions_in(body):
                if g not in seen_fn:
                    fns.add(g)
                    work.append(g)
        self.functions = sorted(fns)
        self.tables = sorted(t for t in tables if not t.startswith(("auth.", "storage.")))
        self.storage = any(t.startswith("storage.") for t in tables)
        # columns compared with the user, literal values compared with columns: from every policy and function read
        from .lint import predicates
        for t in self.tables:
            for pol in self.policies(t):
                for expr in (pol.using, pol.check):
                    if not expr:
                        continue
                    pr = predicates(expr, t, lambda n: list(self._cols(n)))
                    if pr.get("top_user"):
                        self.owner_cols.setdefault(t, set()).add(pr["top_user"].lower())
                    for sq in pr["subqueries"]:
                        if sq["user_column"]:
                            self.owner_cols.setdefault(norm(sq["table"]), set()).add(sq["user_column"].lower())
        texts = [f"{pol.using} {pol.check}" for t in self.tables for pol in self.policies(t)] + [self.p.functions[f].sql for f in self.functions]
        for f in self.functions:
            body = self.p.functions[f].sql
            named = self._names_in(body)
            for m in re.finditer(r"(?:(\w+)\.)?\"?(\w+)\"?\s*=\s*(?:\(\s*select\s+)?auth\.uid\(\)|auth\.uid\(\)\s*\)?\s*=\s*(?:(\w+)\.)?\"?(\w+)\"?", body, re.I):
                col = (m.group(2) or m.group(4) or "").lower()
                for t in named:
                    if col and col in self._cols(t):
                        self.owner_cols.setdefault(t, set()).add(col)
        for text in texts:
            for m in re.finditer(r"(?:(\w+)\.)?\"?(\w+)\"?\s*(?:=|<>|!=)\s*'([^']*)'", text):
                col = m.group(2).lower()
                for t in self.tables:
                    if col in self._cols(t):
                        self.literals.setdefault((t, col), [])
                        if m.group(3) not in self.literals[(t, col)]:
                            self.literals[(t, col)].append(m.group(3))
            for m in re.finditer(r"\"?(\w+)\"?\s+IN\s*\(\s*('(?:[^']*)'(?:\s*,\s*'[^']*')*)\s*\)", text, re.I):
                col = m.group(1).lower()
                for t in self.tables:
                    if col in self._cols(t):
                        vals = re.findall(r"'([^']*)'", m.group(2))
                        self.literals.setdefault((t, col), [])
                        self.literals[(t, col)] += [v for v in vals if v not in self.literals[(t, col)]]
        for t in self.tables:
            pk = self.pk(t)
            if len(pk) == 1 and (pk[0] in self.owner_cols.get(t, set()) or self._fk_parent(t, pk[0]) == "auth.users"):
                self.user_tables.add(t)

    def sql_name(self, t: str) -> str:
        """The table as the repository's SQL spells it (`"public"."ActionEvent"`): its policies are created on that name."""
        tab = self.p.table(t)
        name = tab.name.replace('"', "") if tab is not None else t
        return q(name if "." in name else f"{norm(t).split('.')[0]}.{name}")

    def _cols(self, t: str) -> dict:
        tab = self.p.table(t)
        return {k.lower(): v for k, v in tab.columns.items()} if tab is not None else {}

    def pk(self, t: str) -> list[str]:
        tab = self.p.table(t)
        ix = next((i for i in tab.indexes if i.primary), None) if tab is not None else None
        return [c.column for c in ix.columns] if ix else []

    def _fk_parent(self, t: str, col: str) -> str:
        bare = t.split(".")[-1]
        for fk in self.p.fks:
            if fk["table"].split(".")[-1].lower() == bare and len(fk["columns"]) == 1 and fk["columns"][0].lower() == col.lower():
                return norm(fk["parent"])
        return ""

    def rows(self, t: str, size: int) -> int:
        if t in self.user_tables:
            return int(self.st["users"])
        if t == self.guarded:
            return size
        return max(int(size * float(self.st["other_share"])), 10)


def _create_table_sql(plan: Plan, t: str) -> tuple[str, dict[str, str]]:
    tab = plan.p.table(t)
    cols = {}
    for name, typ in tab.columns.items():
        typ = re.sub(r"\s+(?:GENERATED|DEFAULT|COLLATE)\b.*$", "", typ, flags=re.I | re.S).strip() or "text"
        typ = re.sub(r"\bserial\b", "integer", re.sub(r"\bbigserial\b", "bigint", re.sub(r"\bsmallserial\b", "smallint", typ, flags=re.I), flags=re.I), flags=re.I)
        cols[name] = typ
    pk = plan.pk(t)
    body = ", ".join(f'"{c}" {ty}' for c, ty in cols.items())
    if pk:
        body += ", PRIMARY KEY (" + ", ".join(f'"{c}"' for c in pk) + ")"
    return f"CREATE TABLE {plan.sql_name(t)} ({body})", cols


def _value(plan: Plan, t: str, col: str, typ: str, rows_of) -> str:
    """The generated value of one column for row i (a series column `i`)."""
    low = col.lower()
    fam = family(typ)
    users = int(plan.st["users"])
    pk = [c.lower() for c in plan.pk(t)]
    # the type's own name: `"Store" NOT NULL` is the enum "Store" (enums are keyed as written; compared case-blind)
    base = re.sub(r"\s+(?:NOT\s+NULL|NULL|PRIMARY|UNIQUE|REFERENCES|CHECK|CONSTRAINT)\b.*$", "", typ, flags=re.I | re.S).strip()
    enums = {k.lower(): v for k, v in plan.p.enums.items()}
    enum = enums.get(base.split(".")[-1].strip('"').lower()) if fam == "text" else None
    typ = base if enum else typ
    parent = plan._fk_parent(t, col)
    user_ref = parent == "auth.users" or low in plan.owner_cols.get(t, set()) or (parent and parent in plan.user_tables)
    if low in pk and len(pk) == 1:
        if t in plan.user_tables:
            return f"md5('u' || i)::uuid" if fam == "uuid" else ("i" if fam == "int" else f"'u' || i")
        return {"uuid": f"md5('{t}' || i)::uuid", "int": "i"}.get(fam, f"'{t.split('.')[-1]}' || i")
    if user_ref and fam in ("uuid", "text"):
        expr = f"md5('u' || (1 + (i - 1) % {users}))"
        return expr + "::uuid" if fam == "uuid" else expr
    if parent and parent in rows_of and fam in ("uuid", "int", "text"):
        n = max(rows_of[parent], 1)
        k = f"(1 + ((i * 7919) % {n}))"
        return {"uuid": f"md5('{parent}' || {k})::uuid", "int": k}.get(fam, f"'{parent.split('.')[-1]}' || {k}")
    lits = plan.literals.get((t, low))
    if enum:
        others = [e for e in enum if e not in (lits or [])] or enum
        arr = "ARRAY[" + ", ".join("'" + e.replace("'", "''") + "'" for e in others) + f"]::{typ}[]"
        if lits:
            return f"(CASE WHEN i % 10 = 0 THEN '{lits[0]}' ELSE ({arr})[1 + i % {len(others)}] END)::{typ}"
        return f"({arr})[1 + i % {len(others)}]"
    if fam == "text" and not KNOWN_TYPE.match(typ.strip()):
        return "NULL"           # a range, a domain, a composite: not generated (no policy here compares it)
    if lits and fam == "text":
        return f"CASE WHEN i % 10 = 0 THEN '{lits[0]}' ELSE 'v' || (i % 7) END"
    if lits and fam == "bool":
        return "(i % 10 = 0)"
    return {"uuid": f"md5('{t}.{low}' || i)::uuid", "int": "(i % 1000)", "bool": "(i % 2 = 0)",
            "time": "now() - (i || ' minutes')::interval", "date": "current_date - (i % 365)", "json": "'{}'::jsonb",
            "num": "(i % 100)", "tsv": "to_tsvector('simple', 'w' || (i % 100))", "bytes": "'\\x00'::bytea",
            "inet": "'10.0.0.1'::inet", "clock": "'12:00'::time", "interval": "'1 hour'::interval",
            "array": "'{}'"}.get(fam, f"'{low}' || i")


class Env:
    """One database built for one guarded table at one size."""

    def __init__(self, sb, plan: Plan, size: int, log=None, deadline: float | None = None, timeout_s: float = 0):
        self.sb, self.plan, self.size, self.log = sb, plan, size, log or (lambda s: None)
        self.db = None
        self.notes: list[str] = []
        self.left_out: dict[str, str] = {}      # policy of the guarded table -> why it was not created
        self.uid = ""
        self.deadline = deadline                # time.monotonic() past which no statement is started (OverTime)
        self.timeout_ms = int(float(timeout_s or 0) * 1000)     # statement_timeout of each statement run as the user

    def check_time(self) -> None:
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise OverTime("the rls kind's sandbox time (setting max_seconds) was reached")

    def _admin(self):
        return self.db.admin()

    def build(self) -> None:
        plan = self.plan
        self.check_time()
        self.db = self.sb.database()
        c = self._admin()
        try:
            c.run("SET check_function_bodies = off")
            for r in ROLES:
                try:
                    c.run(f"DO $$ BEGIN CREATE ROLE {r} NOLOGIN; EXCEPTION WHEN duplicate_object THEN NULL; END $$")
                except Exception:       # noqa: BLE001
                    pass
            for stmt in AUTH_SQL + (STORAGE_SQL if plan.storage else []):
                c.run(stmt)
            have = set()
            for ext in ("pgcrypto", "pg_trgm", "citext", "uuid-ossp", "vector"):
                try:
                    c.run(f'CREATE EXTENSION IF NOT EXISTS "{ext}"')
                    have.add(ext)
                except Exception:       # noqa: BLE001
                    pass
            for stmt in plan.p.types:
                if "." in stmt.split("(")[0]:
                    m = re.search(r"TYPE\s+\"?(\w+)\"?\.", stmt, re.I)
                    if m:
                        c.run(f'CREATE SCHEMA IF NOT EXISTS "{m.group(1)}"')
                try:
                    c.run(stmt)
                except Exception:       # noqa: BLE001 -- a type that does not build: its columns become text
                    pass
            users = int(plan.st["users"])
            c.run(f"INSERT INTO auth.users (id, email) SELECT md5('u' || i)::uuid, 'u' || i || '@example.test' FROM generate_series(1, {users}) i")
            rows_of = {t: plan.rows(t, self.size) for t in plan.tables}
            rows_of["auth.users"] = users
            self.notes += [f"{t}: no CREATE TABLE in the repository; built from the columns its policies, functions and "
                           f"statements name" for t in plan.tables if t in getattr(plan.p, "inferred", {})]
            for t in plan.tables:
                if "." in t:
                    c.run(f'CREATE SCHEMA IF NOT EXISTS "{t.split(".")[0]}"')
                sql, cols = _create_table_sql(plan, t)
                try:
                    c.run(sql)
                except Exception:       # noqa: BLE001 -- a type the server does not know: text
                    # pgvector's type only when the server has the extension (stock PostgreSQL images do not)
                    cols = {k: (v if KNOWN_TYPE.match(v) and ("vector" in have or not re.match(r"vector\b", v, re.I)) else "text")
                            for k, v in cols.items()}
                    pk = plan.pk(t)
                    body = ", ".join(f'"{k}" {v}' for k, v in cols.items()) + (", PRIMARY KEY (" + ", ".join(f'"{x}"' for x in pk) + ")" if pk else "")
                    c.run(f"CREATE TABLE {plan.sql_name(t)} ({body})")
                    self.notes.append(f"{t}: a column type not in the repository's SQL built as text")
                names = list(cols)
                exprs = [_value(plan, t, k, v, rows_of) for k, v in cols.items()]
                try:
                    c.run(f"INSERT INTO {plan.sql_name(t)} ({', '.join(chr(34) + k + chr(34) for k in names)}) SELECT {', '.join(exprs)} "
                          f"FROM generate_series(1, {rows_of[t]}) i ON CONFLICT DO NOTHING")
                except Exception as e:      # noqa: BLE001
                    raise BuildError(f"rows of {t}: {str(e)[:200]}") from None
                for ix in plan.p.indexes_on(t):
                    if ix.primary:
                        continue
                    cols_sql = ", ".join(x.text if not x.column else f'"{x.column}"' for x in ix.columns)
                    stmt = f"CREATE {'UNIQUE ' if ix.unique else ''}INDEX ON {plan.sql_name(t)} USING {ix.method} ({cols_sql})"
                    if ix.include:
                        stmt += " INCLUDE (" + ", ".join(f'"{x}"' for x in ix.include) + ")"
                    if ix.where:
                        stmt += f" WHERE {ix.where}"
                    try:
                        c.run(stmt)
                    except Exception:       # noqa: BLE001 -- generated rows that break a unique index: not built, said
                        self.notes.append(f"an index of {t} not built on generated rows")
            for f in plan.functions:
                try:
                    c.run(plan.p.functions[f].sql)
                except Exception as e:      # noqa: BLE001
                    self.notes.append(f"function {f} not created: {str(e)[:80]}")
            for t in plan.tables:
                if t in plan.p.rls or t == plan.guarded:
                    c.run(f"ALTER TABLE {plan.sql_name(t)} ENABLE ROW LEVEL SECURITY")
                for pol in plan.policies(t):
                    try:
                        c.run(pol.sql)
                    except Exception as e:      # noqa: BLE001 -- left out and said: the other policies are still measured
                        msg = str(e)
                        why = re.search(r"'M': '([^']*)'", msg)
                        why = why.group(1) if why else msg[:120]
                        if t == plan.guarded:
                            self.left_out[pol.name] = why
                        self.notes.append(f"policy {pol.name} of {t} left out: {why}"[:160])
            schemas = sorted({t.split(".")[0] for t in plan.tables} | {"public", "auth", "extensions"} | ({"storage"} if plan.storage else set()))
            for s in schemas:
                c.run(f'GRANT USAGE ON SCHEMA "{s}" TO anon, authenticated, service_role')
                c.run(f'GRANT ALL ON ALL TABLES IN SCHEMA "{s}" TO anon, authenticated, service_role')
                c.run(f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA "{s}" TO anon, authenticated, service_role')
            c.run("ANALYZE")
            self.uid = c.run("SELECT md5('u' || 1)::uuid::text")[0][0]
        finally:
            c.close()

    def drop(self) -> None:
        if self.db is not None:
            self.sb.drop(self.db)

    # -- running as the user ---------------------------------------------------------------------------------------
    def _as_user(self, c) -> None:
        c.run("BEGIN")
        if self.timeout_ms:
            c.run(f"SET LOCAL statement_timeout = {self.timeout_ms}")
        c.run("SET LOCAL ROLE authenticated")
        c.run("SELECT set_config('request.jwt.claims', :claims, true)", claims=json.dumps({"sub": self.uid, "role": "authenticated"}))

    def measure(self, sql: str, runs: int, compare: str | None = None) -> dict:
        """{pages, rows_read, ms[], hash, rows} of one statement run as the user."""
        from ...engines.postgres import walk_plan
        c = self._admin()
        try:
            ms, pages, read = [], 0, 0
            for _ in range(runs + 1):           # the first run warms the cache, not counted
                self.check_time()
                self._as_user(c)
                try:
                    out = c.run("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql)
                finally:
                    c.run("ROLLBACK")
                doc = out[0][0]
                doc = json.loads(doc) if isinstance(doc, str) else doc
                top = doc[0]
                node = top["Plan"]
                ms.append(float(top.get("Execution Time") or 0))
                pages = int(node.get("Shared Hit Blocks") or 0) + int(node.get("Shared Read Blocks") or 0)
                scans: list = []
                walk_plan(node, scans, {})
                read = sum(s["rows"] for s in scans)
            ms = ms[1:]
            self.check_time()
            self._as_user(c)
            try:
                cmp = compare or sql
                if re.match(r"\s*(UPDATE|DELETE|INSERT)\b", cmp, re.I):
                    h, n = c.run(f"WITH x AS ({cmp}) SELECT md5(coalesce(string_agg(x::text, '|' ORDER BY x::text), '')), count(*) FROM x")[0]
                else:
                    h, n = c.run(f"SELECT md5(coalesce(string_agg(x::text, '|' ORDER BY x::text), '')), count(*) FROM ({cmp}) x")[0]
            finally:
                c.run("ROLLBACK")
            return {"pages": pages, "rows_read": read, "ms": ms, "ms_median": statistics.median(ms), "hash": h, "rows": int(n)}
        finally:
            c.close()

    def run_admin(self, stmts: list[str]) -> None:
        c = self._admin()
        try:
            for s in stmts:
                c.run(s)
        finally:
            c.close()

    def value_of(self, table: str, col: str) -> str | None:
        """A value of a column on a row the user owns (else any row), as text: for a statement's run-time part."""
        c = self._admin()
        try:
            owner = sorted(self.plan.owner_cols.get(norm(table), set()))
            where = f" WHERE \"{owner[0]}\" = '{self.uid}'" if owner else ""
            got = c.run(f'SELECT "{col}"::text FROM {self.plan.sql_name(norm(table))}{where} LIMIT 1')
            if not got and where:
                got = c.run(f'SELECT "{col}"::text FROM {self.plan.sql_name(norm(table))} LIMIT 1')
            return got[0][0] if got and got[0][0] is not None else None
        except Exception:       # noqa: BLE001
            return None
        finally:
            c.close()


def timed(fn, *a):
    t0 = time.monotonic()
    out = fn(*a)
    return out, time.monotonic() - t0
