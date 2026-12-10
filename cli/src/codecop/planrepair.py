"""Plan repair: a statement that does not plan against the schema CodeCop assembled gets one typed repair of that
schema (or of a stand-in value) at a time, read from the server's error, and is planned again.

A repository often states its schema only in part: a table defined in a test fixture with the few columns the test
needs, a column added by a migration CodeCop does not read, a column typed by its name where the code compares it with
a UUID. The statement under test is never rewritten: only the definitions the sandbox builds and the stand-in values
of its parameters change. Repairs, one per round (`[baseline] plan_repair_rounds`, 0 = off):

  add_column       a column the statement reads that the table lacks: its source table is found through the statement's
                   scopes (an alias of a CTE or subquery is followed to the table it reads), typed as usageschema types
                   a column (what it is compared with or passed to across every gated statement, then its name);
                   ALTER TABLE ADD COLUMN, and the definition the bench builds gets it too
  retype_column    a column whose type the server refuses where the statement uses it (PostgreSQL's operator, function,
                   COALESCE and boolean errors; ClickHouse's "no supertype for types String, UUID"): the type it is
                   used as
  replacing_engine a ClickHouse table read with FINAL whose definition is a plain MergeTree: ReplacingMergeTree, keys kept
  table_copy       a table the statement names in another database or schema (`archive.t`, a ClickHouse
                   `{db:Identifier}.t`): the table is built there too, from the same definition
  stand_in         a stand-in value the server could not read as the type it needs (its value names it in the error), an
                   unset ClickHouse substitution, or a PostgreSQL parameter on one side of a refused operator: retyped and
                   given a neutral value of the type it is used as

Every definition a repair changed is labelled (`inferred`, `plan_repaired`: what was done and why): a finding on it is
"assembled", never a claim about production's table. A statement still refused when no rule applies keeps its class
and `repair_left` says why (`no_rule`, `did_not_help`, `rounds_used`). After these rules: the type a function needs
and the statement's own literals (plandemand.py), then, in a paid scan, the agent (planagent.py, `Repairer.fallback`);
`FALLBACK`, when set, is asked last.
Nothing here reads production; every statement it sends is DDL or EXPLAIN on the sandbox's empty tables.
"""

from __future__ import annotations

import re
from collections import Counter

DEFAULT_ROUNDS = 24
# FALLBACK(cand, error, engine, definitions) -> one repair dict or None: the last resort once no rule applies
FALLBACK = None

UUID_VALUE = "00000000-0000-4000-8000-000000000001"


def _bare(name: str) -> str:
    return re.sub(r"[`\"\[\]]", "", name or "").split(".")[-1].lower()


def _ident(name: str, engine: str) -> str:
    return "`" + name.replace("`", "") + "`" if engine == "clickhouse" else '"' + name.replace('"', '""') + '"'


# ---- values of a type -----------------------------------------------------------------------------------------------

def neutral(typ: str, engine: str):
    """A value the server reads as `typ` (a stand-in: it selects nothing in particular)."""
    t = re.sub(r"^(?:Nullable|LowCardinality)\((.*)\)$", r"\1", (typ or "").strip())
    low = t.lower()
    if engine == "clickhouse":
        if low.startswith("array("):
            return "[]"
        if low.startswith(("map(", "json", "object(")):
            return "{}"
        if low.startswith("tuple("):
            return None
        if low.startswith("uuid"):
            return UUID_VALUE
        if re.match(r"u?int|float|decimal|bool", low):
            return 1
        if low.startswith("datetime"):
            return "2026-01-01 00:00:00"
        if low.startswith("date"):
            return "2026-01-01"
        if low.startswith("ipv4"):
            return "10.0.0.1"
        if low.startswith("ipv6"):
            return "::1"
        return "qopt"
    if low.endswith("[]"):
        return "{}"
    if low == "uuid":
        return UUID_VALUE
    if re.match(r"(?:small|big)?int|integer|numeric|decimal|real|double|float", low):
        return 1
    if low.startswith("bool"):
        return "true"
    if low.startswith("timestamp"):
        return "2026-01-01 00:00:00"
    if low.startswith("date"):
        return "2026-01-01"
    if low.startswith("time"):
        return "00:00:00"
    if low.startswith("interval"):
        return "1 day"
    if low in ("json", "jsonb"):
        return "{}"
    if low in ("inet", "cidr"):
        return "10.0.0.1"
    return "qopt"


PG_TYPE_NAMES = {"timestamp with time zone": "timestamptz", "timestamp without time zone": "timestamp", "character varying": "varchar",
                 "double precision": "double precision", "time with time zone": "timetz", "time without time zone": "time"}


def pg_type_name(t: str) -> str:
    """The server's spelling of a type in an error (`timestamp with time zone`, `character varying[]`) as a cast type."""
    t = (t or "").strip().lower()
    arr = t.endswith("[]")
    base = t[:-2] if arr else t
    return PG_TYPE_NAMES.get(base, base) + ("[]" if arr else "")


# ---- reading the statement ------------------------------------------------------------------------------------------

def _scopes(sql: str, engine: str):
    from sqlglot.optimizer.scope import traverse_scope
    from .definitions import _parse
    tree = _parse(sql, engine)
    if tree is None:
        return []
    try:
        return traverse_scope(tree)
    except Exception:       # noqa: BLE001 - a statement sqlglot cannot scope: the error text is read instead
        return []


def _source_tables(src, column: str, depth: int = 0) -> list[str]:
    """The tables a source of a scope gives `column` from: a table itself, or a CTE / subquery followed to the table its
    `*` (or a same-named plain column) reads. [] when the subquery computes the column (an alias of an expression)."""
    from sqlglot import exp
    if isinstance(src, exp.Table):
        return [".".join(p for p in (src.db, src.name) if p)] if src.name else []
    if depth > 6 or not hasattr(src, "expression"):
        return []
    sel = src.expression
    if not isinstance(sel, exp.Select):
        return []
    star = any(isinstance(p, exp.Star) or (isinstance(p, exp.Column) and isinstance(p.this, exp.Star)) for p in sel.expressions)
    named = [p for p in sel.expressions if p.alias_or_name.lower() == column.lower()]
    if named and not (isinstance(named[0], exp.Column) and named[0].name.lower() == column.lower()):
        return []           # the subquery computes it: not a table's column
    if not star and not named:
        return []
    out: list[str] = []
    for inner in src.sources.values():
        out += _source_tables(inner, column, depth + 1)
    return out


def owner_tables(sql: str, engine: str, column: str, qualifier: str = "") -> list[str] | None:
    """The tables `column` (read as `qualifier.column`, or unqualified) can come from in `sql`, through its scopes.
    None when the statement does not parse."""
    scopes = _scopes(sql, engine)
    if not scopes:
        return None
    from .definitions import _find_source
    out: list[str] = []
    col = column.lower()
    for scope in scopes:
        for c in scope.columns:
            parts = [p.name for p in c.parts] if c.parts else [c.name]
            if not parts or parts[-1].lower() != col:
                if qualifier and len(parts) >= 2 and parts[0].lower() == qualifier.lower() and parts[1].lower() == col:
                    pass            # `q.col.path`: a JSON column read by path through its table
                else:
                    continue
            if qualifier:
                if len(parts) < 2 or parts[0].lower() != qualifier.lower():
                    continue
                src = _find_source(scope, parts[0]) or _find_source(scope, qualifier)
                if src is not None:
                    out += _source_tables(src, column)
                continue
            if len(parts) > 1:
                continue
            for src in scope.sources.values():
                out += _source_tables(src, column)
    return list(dict.fromkeys(out))


def _group_end(text: str, i: int) -> int:
    """Just past the parenthesis group that opens at `i`."""
    depth, quote = 0, ""
    for j in range(i, len(text)):
        ch = text[j]
        if quote:
            quote = "" if ch == quote else quote
        elif ch == "'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return j + 1
    return len(text)


def _table_aliases(sql: str) -> dict[str, str]:
    from .typedparams import tables_of
    return tables_of(sql)


# ---- the column list of a definition ---------------------------------------------------------------------------------

def _column_list(create_sql: str, name: str) -> tuple[int, int] | None:
    from .rank import CREATE_COLUMNS, _columns
    got = _columns(create_sql, name)
    if got is None:
        return None
    want = _bare(name)
    found = [m for m in CREATE_COLUMNS.finditer(create_sql) if _bare(m.group(1)) == want] or list(CREATE_COLUMNS.finditer(create_sql))[:1]
    return (found[0].end(), got[0]) if found else None


def columns_of(d: dict) -> dict[str, str]:
    """{column lower: its type text} of a definition."""
    from .rank import _columns
    got = _columns(d.get("create_sql") or "", d.get("name") or "")
    out = {}
    for k, v in ((got or (0, {}))[1]).items():
        name = k.strip("`\"")
        rest = v.split(None, 1)[1] if len(v.split(None, 1)) > 1 else ""
        out[name.lower()] = rest
    return out


def retype_in(create_sql: str, name: str, column: str, typ: str) -> str:
    """The script with `column`'s whole specification in `name`'s column list replaced by `typ` (its default and
    constraints go with it: the column is the repair's now)."""
    span = _column_list(create_sql, name)
    if span is None:
        return create_sql
    a, b = span
    body = create_sql[a:b]
    m = re.search(rf"(^|[,(\n])(\s*)([`\"]?){re.escape(column)}\3\s+", body, re.I)
    if not m:
        return create_sql
    start = m.end()
    depth, quote, end = 0, "", len(body)
    for i in range(start, len(body)):
        ch = body[i]
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            end = i
            break
    new_body = body[:start] + typ + (body[end:] if end < len(body) else "\n")
    return create_sql[:a] + new_body + create_sql[b:]


def rename_in(create_sql: str, old: str, new: str, engine: str) -> str:
    """The script with the table `old` named `new` (CREATE TABLE, its indexes and ALTERs)."""
    parts = [re.escape(p) for p in old.replace('"', "").replace("`", "").split(".")]
    q = r"[`\"]?"
    rx = r"(?:" + q + r"\w+" + q + r"\.)?" + q + parts[-1] + q + r"(?![\w.`\"])"
    target = ".".join(_ident(p, engine) for p in new.split("."))
    out = re.sub(r"(\bCREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)" + rx, lambda m: m.group(1) + target, create_sql, flags=re.I)
    out = re.sub(r"(\bON\s+(?:ONLY\s+)?)" + rx, lambda m: m.group(1) + target, out, flags=re.I)
    out = re.sub(r"(\bALTER\s+TABLE\s+(?:ONLY\s+)?(?:IF\s+EXISTS\s+)?)" + rx, lambda m: m.group(1) + target, out, flags=re.I)
    return out


# ---- the repairer ---------------------------------------------------------------------------------------------------

class Repairer:
    """One per gate run: the sandbox, the definitions by bare name, and the hints of every gated statement."""

    def __init__(self, sb, engine: str, defs: dict[str, dict], built: set[str], statements: list[str], log=lambda msg: None):
        self.sb, self.engine, self.defs, self.built, self.log = sb, engine, defs, built, log
        self.notes: dict[str, list[str]] = {}            # bare -> what was done to its definition
        self.copies: dict[str, dict] = {}                # qualified name -> definition built there
        self._statements = statements
        self._hints: dict[str, Counter] | None = None
        # check(bare, joins_only) -> True when every statement that planned before still plans on the changed table (set
        # by the gate); joins_only: an added column can only break a statement that reads another table beside it
        # (an unqualified name both now have)
        self.check = lambda bare, joins_only=False: True
        self._joins_only = False
        # fallback(repairer, cand, error) -> a repair dict or None: asked once no rule applies (planagent.py sets it)
        self.fallback = None

    # -- type of a column from how every gated statement uses it (usageschema's evidence order)
    def _type_for(self, column: str, json_path: bool = False) -> str:
        from . import usageschema as U
        if self._hints is None:
            self._hints = {}
            for sql in self._statements:
                for c, hs in U.hints_of(sql).items():
                    h = self._hints.setdefault(c, Counter())
                    for x in hs:
                        h[x] += 1
        typ = "JSON" if json_path else U._type_of(column, self._hints.get(column.lower()) or Counter())
        return U.pg_type(typ) if self.engine == "postgres" else typ

    def _note(self, bare: str, text: str) -> None:
        self.notes.setdefault(bare, [])
        if text not in self.notes[bare]:
            self.notes[bare].append(text)

    def _rebuild(self, bare: str, create_sql: str) -> str | None:
        """The table built again from the changed script: None, or the server's error (the old one is built back)."""
        d = self.defs[bare]
        old = d.get("create_sql") or ""
        try:
            self.sb.create_table({**d, "create_sql": create_sql})
        except Exception as e:       # noqa: BLE001
            try:
                self.sb.create_table(d)
            except Exception:       # noqa: BLE001
                pass
            return str(e)[:300]
        self.defs[bare] = {**d, "create_sql": create_sql}
        if old == create_sql:
            return "unchanged"
        if not self.check(bare, self._joins_only):
            # a statement that planned on the table before does not now: the repair is wrong for the table, built back
            self.defs[bare] = d
            try:
                self.sb.create_table(d)
            except Exception:       # noqa: BLE001
                pass
            return "breaks a statement that planned"
        self._last = (bare, d)
        return None

    def mark(self) -> tuple[dict, dict]:
        """What the schema is now: restore(mark) builds back every table a later repair changed."""
        return dict(self.defs), {k: list(v) for k, v in self.notes.items()}

    def restore(self, mark: tuple[dict, dict]) -> None:
        """A statement that still does not plan after its repairs: its schema repairs are not kept (unverified)."""
        defs, notes = mark
        for q in [k for k in self.defs if k not in defs]:
            copy = self.copies.pop(self.defs.pop(q)["name"], None)
            if copy is not None:
                try:
                    self.sb.release([copy["name"]]) if self.engine == "clickhouse" else self.sb.execute(f"DROP TABLE IF EXISTS {self.sb._q(copy['name'])}")
                except Exception:       # noqa: BLE001
                    pass
        for bare, d in defs.items():
            if self.defs.get(bare) is not d:
                try:
                    self.sb.create_table(d)
                except Exception:       # noqa: BLE001
                    continue
                self.defs[bare] = d
        self.notes = notes

    def undo(self, rep: dict) -> None:
        """A schema repair after which the statement fails as before: the table is built back as it was."""
        if rep.get("kind") not in ("add_column", "retype_column", "replacing_engine") or not getattr(self, "_last", None):
            return
        bare, d = self._last
        self._last = None
        try:
            self.sb.create_table(d)
        except Exception:       # noqa: BLE001
            return
        self.defs[bare] = d
        if self.notes.get(bare):
            self.notes[bare].pop()
            if not self.notes[bare]:
                self.notes.pop(bare)

    def key(self, table: str) -> str:
        """The definition a name in a statement builds: a copy built under that qualified name, else the bare name's."""
        q = re.sub(r"[`\"]", "", table or "").lower()
        return q if q in self.defs else _bare(table)

    def _table_of(self, cand: dict, table: str) -> str | None:
        b = self.key(table)
        return b if b in self.defs and b in self.built else None

    # -- repairs
    def add_column(self, cand: dict, column: str, qualifier: str = "", scope_hint: str = "", json_path: bool = False,
                   table: str = "") -> dict | None:
        sql = cand.get("baseline_sql") or ""
        tables = [table] if table else owner_tables(sql, self.engine, column, qualifier)
        if tables is None or not tables:
            # the error's scope text, or the statement's own aliases, when sqlglot does not read it
            names: list[str] = []
            if qualifier:
                t = _table_aliases(sql).get(qualifier.lower())
                names = [t] if t else []
            elif scope_hint:
                body = scope_hint
                cte = re.match(r"(\w+)(?:\s+AS\s+\w+)?\s*[.(]?", scope_hint)
                if cte and not re.match(r"(?i)SELECT|WITH\b", scope_hint):
                    # `in scope reqs AS r`: the CTE's own text, read for the one table it selects from
                    at = re.search(rf"\b{re.escape(cte.group(1))}\s+AS\s*\(", sql, re.I)
                    body = sql[at.end() - 1: _group_end(sql, at.end() - 1)] if at else ""
                names = re.findall(r"\bFROM\s+([\w.`\"]+)", body, re.I)
                names = names if len(set(names)) == 1 and not re.search(r"\bJOIN\b", body, re.I) else []
                names = [n for n in names if self.key(n) in self.defs]
            if not names and not qualifier and len({self.key(t) for t in cand.get("tables") or []}) == 1:
                names = list(cand.get("tables") or [])
            tables = names
        lacking = [b for b in dict.fromkeys(self.key(t) for t in tables) if self._table_of(cand, b) and column.lower() not in columns_of(self.defs[b])]
        if len(lacking) > 1 and scope_hint:
            hinted = [b for b in lacking if re.search(rf"\b{re.escape(b)}\b", scope_hint, re.I)]
            lacking = hinted or lacking
        if len(lacking) != 1:
            return None
        bare = lacking[0]
        if re.fullmatch(r"[A-Z][A-Z0-9]*_[A-Z0-9_]+", column) and not any(re.fullmatch(r"[A-Z0-9_]+", c) for c in columns_of(self.defs[bare])):
            return None         # an upper-case marker among lower-case columns: a part the code splices in at run time
        d = self.defs[bare]
        typ = self._type_for(column, json_path)
        from .definitions import _add_columns
        have = columns_of(d)
        adds = {column: typ}
        # the other columns the statement reads from this table (its scopes say so) and the definition lacks: added with it,
        # so a statement short of many columns is not one round each
        from .usageschema import columns_used
        for c, is_json in ((columns_used(sql, self.engine) or {}).get(_bare(d["name"])) or {}).items():
            if c.lower() not in have and c.lower() not in {a.lower() for a in adds} and re.fullmatch(r"\w+", c) and \
                    not re.fullmatch(r"[A-Z][A-Z0-9]*_[A-Z0-9_]+", c):
                adds[c] = self._type_for(c, is_json)
        script = _add_columns(d.get("create_sql") or "", d["name"], [f"{_ident(c, self.engine)} {t}" for c, t in adds.items()])
        if script == d.get("create_sql"):
            return None
        self._joins_only = True
        try:
            err = self._rebuild(bare, script)
        finally:
            self._joins_only = False
        if err:
            return None
        why = "read by path, typed JSON" if json_path else f"typed {typ} from how the statements use it"
        more = [f"{c} {t}" for c, t in adds.items() if c != column]
        self._note(bare, f"column {column} added ({why})" + (f"; with {', '.join(more)} the statement also reads" if more else ""))
        return {"kind": "add_column", "table": d["name"], "column": column, "type": typ, "also": more,
                "detail": f"{d['name']}.{column} {typ} added: the statement reads it and the definition lacks it ({why})"
                          + (f"; also {', '.join(more)}" if more else "")}

    def retype_column(self, table: str, column: str, typ: str, why: str) -> dict | None:
        bare = self.key(table)
        if bare not in self.defs or bare not in self.built or self.defs[bare].get("source") == "real catalog":
            return None
        have = columns_of(self.defs[bare]).get(column.lower())
        if have is None or have.split()[0:1] == [typ] or typ.lower() in ("unknown", ""):
            return None
        d = self.defs[bare]
        script = retype_in(d.get("create_sql") or "", d["name"], column, typ)
        if script == d.get("create_sql") or self._rebuild(bare, script):
            return None
        self._note(bare, f"column {column} retyped {typ} ({why})")
        return {"kind": "retype_column", "table": d["name"], "column": column, "type": typ,
                "detail": f"{d['name']}.{column} retyped {have.split()[0] if have else '?'} -> {typ}: {why}"}

    def replacing_engine(self, cand: dict) -> dict | None:
        sql = cand.get("baseline_sql") or ""
        for t in cand.get("tables") or []:
            bare = self.key(t)
            d = self.defs.get(bare)
            if d is None or bare not in self.built:
                continue
            script = d.get("create_sql") or ""
            if not re.search(rf"\b{re.escape(bare)}\b[`\"]?(?:\s+(?:AS\s+)?\w+)?\s+FINAL\b", sql, re.I):
                continue
            new = re.sub(r"\bENGINE\s*=\s*MergeTree\b(?:\s*\(\s*\))?", "ENGINE = ReplacingMergeTree()", script, count=1, flags=re.I)
            if new == script or self._rebuild(bare, new):
                continue
            self._note(bare, "built as ReplacingMergeTree: the code reads it with FINAL")
            return {"kind": "replacing_engine", "table": d["name"],
                    "detail": f"{d['name']} built as ReplacingMergeTree (its definition says MergeTree; the code reads it with FINAL)"}
        return None

    def table_copy(self, cand: dict, qualified: str) -> dict | None:
        """`db.t` (or `schema.t`) the statement names, built from t's definition."""
        bare = _bare(qualified)
        d = self.defs.get(bare)
        if d is None or bare not in self.built or qualified.lower() in self.defs or "." not in qualified:
            return None
        script = rename_in(d.get("create_sql") or "", d["name"], qualified, self.engine)
        copy = {**d, "name": qualified, "create_sql": script, "inferred": True, "copy_of": d["name"]}
        try:
            self.sb.create_table(copy)
        except Exception:       # noqa: BLE001
            return None
        self.copies[qualified] = copy
        q = qualified.lower()
        self.defs[q], self.built = copy, self.built | {q}
        self._note(q, f"built from {d['name']}'s definition: a statement names it in {qualified.split('.')[0]}")
        return {"kind": "table_copy", "table": qualified, "detail": f"{qualified} built from {d['name']}'s definition (the statement names it there)"}

    def stand_in(self, cand: dict, name: str, typ: str | None, value, why: str) -> dict | None:
        """Parameter `name` written as `{name:typ}` (its type kept when typ is None) with `value`."""
        sql = cand.get("baseline_sql") or ""
        params = dict(cand.get("params") or {})
        old = re.search(r"\{" + re.escape(name) + r"\s*:\s*([^{}]+)\}", sql)
        if typ:
            if old and old.group(1).strip() == typ and params.get(name) == value:
                return None
            sql = re.sub(r"\{" + re.escape(name) + r"\s*:\s*[^{}]+\}", "{" + name + ":" + typ + "}", sql)
        if value is None:
            return None
        if params.get(name) == value and (not typ or (old and old.group(1).strip() == typ)):
            return None
        params[name] = value
        cand["baseline_sql"], cand["params"] = sql, params
        if typ and isinstance(cand.get("baseline_params"), dict) and isinstance(cand["baseline_params"].get(name), dict):
            cand["baseline_params"][name] = {**cand["baseline_params"][name], "type": typ, "value": value}
        cand.setdefault("assumptions", []).append(f"parameter {name} given {value!r}{' as ' + typ if typ else ''} by the plan gate's repair ({why})")
        return {"kind": "stand_in", "param": name, "type": typ or (old.group(1).strip() if old else ""), "value": value,
                "detail": f"parameter {name} -> {value!r}{' as ' + typ if typ else ''}: {why}"}

    # -- the error -> one repair
    def one(self, cand: dict, error: str) -> dict | None:
        text = str(error or "")
        rep = self._clickhouse(cand, text) if self.engine == "clickhouse" else self._postgres(cand, text) if self.engine == "postgres" else None
        if rep is None and self.engine in ("clickhouse", "postgres"):
            from . import plandemand     # the type a function needs, the statement's own literal (plandemand.py)
            rep = plandemand.literal(self, cand, text) or (plandemand.demand(self, cand, text) if self.engine == "clickhouse" else None)
        if rep is None and self.fallback is not None:
            rep = self.fallback(self, cand, text)       # the agent's repair (planagent.py), where no rule applies
        if rep is None and FALLBACK is not None:
            rep = FALLBACK(cand, text, self.engine, self.defs)
        return rep

    def definitions(self, original: list[dict]) -> list[dict]:
        """The definitions with every repair applied and labelled, then the copies built in other databases."""
        out = []
        for d in original:
            bare = _bare(d["name"])
            got = self.defs.get(bare)
            notes = self.notes.get(bare)
            if notes and got is not None:
                # inferred_from: the report labels a finding on it as measured on a definition inferred from code
                d = {**got, "inferred": True, "plan_repaired": list(notes), "inferred_from": got.get("inferred_from") or len(notes),
                     "basis": (got.get("basis") or "").rstrip() + " Repaired by the plan gate: " + "; ".join(notes) + "."}
            out.append(d)
        for q in self.copies:
            d = self.defs.get(q.lower())
            if d is not None:
                notes = self.notes.get(q.lower()) or []
                out.append({**d, "inferred": True, "plan_repaired": list(notes), "inferred_from": d.get("inferred_from") or 1,
                            "basis": (d.get("basis") or "").rstrip() + " Repaired by the plan gate: " + "; ".join(notes) + "."})
        return out

    # -- ClickHouse
    def _param_by_value(self, cand: dict, shown: str) -> str | None:
        """The parameter whose stand-in value the error shows (it may be cut short)."""
        shown = shown.strip("'\" ")
        if not shown:
            return None
        hits = [n for n, v in (cand.get("params") or {}).items() if isinstance(v, (str, int, float)) and str(v).strip("[]'\"") and
                (str(v) == shown or str(v).strip("[]'\"").startswith(shown) or shown.startswith(str(v).strip("[]'\"")))]
        return hits[0] if len(set(str((cand.get("params") or {})[n]) for n in hits)) == 1 and hits else None

    def _clickhouse(self, cand: dict, text: str) -> dict | None:
        sql = cand.get("baseline_sql") or ""
        m = re.search(r"Substitution `(\w+)` is not set", text)
        if m:
            t = re.search(r"\{" + re.escape(m.group(1)) + r"\s*:\s*([^{}]+)\}", sql)
            if t:
                return self.stand_in(cand, m.group(1), None, neutral(t.group(1), "clickhouse"), "the code's own typed parameter had no value")
        m = re.search(r"Database (\S+?) does(?:n't| not) exist", text)
        if m:
            db = m.group(1).strip("`")
            for t in re.findall(rf"(?<![\w.]){re.escape(db)}\.`?(\w+)`?", re.sub(r"\{(\w+):Identifier\}", lambda x: str((cand.get('params') or {}).get(x.group(1), x.group(0))), sql)):
                rep = self.table_copy(cand, f"{db}.{t}")
                if rep:
                    return rep
            return None
        if re.search(r"ILLEGAL_FINAL|doesn't support FINAL", text):
            return self.replacing_engine(cand)
        m = (re.search(r"Unknown (?:expression|table expression)? ?(?:or function )?identifier `([^`]+)` in scope (.*)", text, re.S)
             or re.search(r"Unknown expression identifier `([^`]+)` in scope (.*)", text, re.S))
        m2 = re.search(r"Identifier '([^']+)' cannot be resolved from (?:subquery|table) with name (\w+)", text)
        m3 = re.search(r"There'?s no column '([^']+)' in table '([^']+)'", text) or re.search(r"Missing columns: '([^']+)'", text)
        if m and "table expression" not in m.group(0)[:30]:
            ident, scope = m.group(1), m.group(2)[:2000]
            parts = ident.split(".")
            if len(parts) == 1:
                return self.add_column(cand, parts[0], scope_hint=scope)
            q, col = parts[0], parts[1]
            aliases = _table_aliases(sql)
            if q.lower() in aliases or owner_tables(sql, "clickhouse", col, q):
                return self.add_column(cand, col, qualifier=q, scope_hint=scope, json_path=len(parts) > 2)
            # `payload.user.id` where `payload` is no table of the scope: a JSON column read by path
            return self._json_column(cand, q, scope)
        if m2:
            ident, q = m2.group(1), m2.group(2)
            parts = ident.split(".")
            col = parts[1] if len(parts) > 1 and parts[0] == q else parts[-1]
            return self.add_column(cand, col, qualifier=q, json_path=len(parts) > 2)
        if m3:
            return self.add_column(cand, m3.group(1).split(".")[-1])
        m = re.search(r"USING \((\w+)\) using identifier '(\w+)' cannot be resolved from (left|right) table expression", text)
        if m:
            return self._using_column(cand, m.group(2), m.group(3))
        m = re.search(r"no supertype for types (\w+(?:\([^)]*\))?), (\w+(?:\([^)]*\))?) .*?arguments (__table\d+\.)?(\w+) (\w+(?:\([^)]*\))?)", text, re.S)
        if m:
            # a column compared with a value of another type the code itself made (`tenant = toUUID(?)`)
            a, b, col, have = m.group(1), m.group(2), m.group(4), m.group(5)
            other = b if have == a else a
            if m.group(3):
                for t in cand.get("tables") or []:
                    if col.lower() in columns_of(self.defs.get(self.key(t)) or {}):
                        rep = self.retype_column(t, col, other, f"the code compares it with a {other}")
                        if rep:
                            return rep
        m = re.search(r"cannot be parsed as (\w+(?:\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\))?) for query parameter '(\w+)'", text)
        if m and m.group(2) in (cand.get("params") or {}) and neutral(m.group(1), "clickhouse") is not None:
            return self.stand_in(cand, m.group(2), None, neutral(m.group(1), "clickhouse"), f"the server could not read its stand-in as {m.group(1)}")
        m = re.search(r"Cannot parse (Date|DateTime|DateTime64|UUID|uuid)\b", text) if "Cannot parse" in text else None
        if m and not re.search(r"Cannot parse (?:uuid|UUID) [^\s:]+|Cannot parse date(?:time)? here", text):
            rep = self._probe(cand, "UUID" if m.group(1).lower() == "uuid" else m.group(1), text)
            if rep:
                return rep
        m = (re.search(r"Cannot (?:convert|parse) string '([^']*)' (?:to|as) (?:type )?(\w+(?:\([^)]*\))?)", text)
             or re.search(r"value '?([^'\s:]+)'? cannot be parsed as (\w+(?:\((?:[^()]|\([^()]*\))*\))?)", text)
             or re.search(r"Cannot parse (?:uuid|UUID) ([^\s:]+)", text) and (re.search(r"Cannot parse (?:uuid|UUID) ([^\s:]+)", text).group(1), "UUID")
             or re.search(r"Cannot parse date(?:time)? here: ([^:]+):", text) and (re.search(r"Cannot parse date(?:time)? here: ([^:]+):", text).group(1),
                                                                                    "Date" if "Cannot parse Date " in text else "DateTime")
             or re.search(r"Cannot parse boolean value here: '([^']*)'", text) and (
                 re.search(r"Cannot parse boolean value here: '([^']*)'", text).group(1), "Bool")
             or re.search(r"Cannot parse input: expected .*? before: '?([^'\s:]+)", text) and (
                 re.search(r"Cannot parse input: expected .*? before: '?([^'\s:]+)", text).group(1), ""))
        if m:
            shown, typ = (m.group(1), m.group(2)) if isinstance(m, re.Match) else m
            name = self._param_by_value(cand, shown)
            if name:
                tok = re.search(r"\{" + re.escape(name) + r"\s*:\s*([^{}]+)\}", sql)
                declared = tok.group(1).strip() if tok else ""
                want = typ or declared
                if want and neutral(want, "clickhouse") is not None:
                    value = neutral(want, "clickhouse")
                    keep = declared.startswith(("String", "Nullable(String")) and not want.startswith(("Array", "Map"))
                    return self.stand_in(cand, name, None if keep else want, str(value) if keep else value,
                                         f"the server could not read its stand-in as {want}")
        return None

    def _using_column(self, cand: dict, column: str, side: str) -> dict | None:
        """`a JOIN b USING (col)` where one side lacks col: the table that side reads (the left: the tables joined
        before, when exactly one of them lacks it)."""
        sql = cand.get("baseline_sql") or ""
        ref = r"([\w.`\"]+)(?:\s+(?:AS\s+)?(?!(?:INNER|LEFT|RIGHT|FULL|CROSS|JOIN|USING|ON|WHERE|GLOBAL|ANY|ALL)\b)\w+)?"
        m = re.search(r"\bJOIN\s+" + ref + r"\s+USING\s*\(\s*" + re.escape(column) + r"\b", sql, re.I)
        if not m:
            return None
        if side == "right":
            names = [m.group(1)]
        else:
            head = sql[:m.start()]
            start = list(re.finditer(r"\bFROM\s+", head, re.I))
            names = re.findall(r"(?:\bFROM|\bJOIN)\s+" + ref, head[start[-1].start():], re.I) if start else []
        lacking = [n for n in names if self._table_of(cand, n) and column.lower() not in columns_of(self.defs[self.key(n)])]
        if len(lacking) != 1:
            return None
        return self.add_column(cand, column, table=lacking[0])

    def _probe(self, cand: dict, typ: str, error: str) -> dict | None:
        """The server could not read some text stand-in as `typ` and does not say which: each text stand-in in turn is
        given a value of `typ` (as text, its declared type kept); the first after which the statement plans or fails
        otherwise is the one."""
        from .plangate import _first_line, _plan_sql
        sql = cand.get("baseline_sql") or ""
        value = str(neutral(typ, "clickhouse"))
        for name, v in (cand.get("params") or {}).items():
            tok = re.search(r"\{" + re.escape(name) + r"\s*:\s*([^{}]+)\}", sql)
            if not tok or not re.fullmatch(r"(?:Nullable\()?String\)?", tok.group(1).strip()) or not re.fullmatch(r"\w+_\d+|qopt", str(v)):
                continue
            trial = {**cand["params"], name: value}
            try:
                self.sb.execute(_plan_sql("clickhouse", sql), trial)
            except Exception as e:      # noqa: BLE001
                if _first_line(str(e)) == _first_line(error):
                    continue
            return self.stand_in(cand, name, None, value, f"the server could not read a text stand-in as {typ}: this one")
        return None

    def _json_column(self, cand: dict, column: str, scope: str) -> dict | None:
        """`col.path` read from a column the definition types as text (or lacks): JSON."""
        tables = [b for b in (self.key(t) for t in cand.get("tables") or []) if b in self.defs and b in self.built]
        if scope:
            hinted = [b for b in tables if re.search(rf"\b{re.escape(b)}\b", scope, re.I)]
            tables = hinted or tables
        having = [b for b in tables if column.lower() in columns_of(self.defs[b])]
        if len(having) == 1:
            have = columns_of(self.defs[having[0]])[column.lower()]
            if not re.match(r"(?:Nullable\()?(?:JSON|Object|Tuple|Map)", have or "", re.I):
                return self.retype_column(self.defs[having[0]]["name"], column, "JSON", "the code reads it by path")
            return None
        if not having and len(tables) == 1:
            return self.add_column(cand, column, scope_hint=scope, json_path=True) if len(tables) == 1 else None
        return None

    # -- PostgreSQL: the caret of the error points into the statement as sent (EXPLAIN + the rendered parameters)
    def _rendered(self, cand: dict) -> tuple[str, list[tuple[int, int, str, str]]]:
        from .engines.postgres import PARAM, render_params
        from .plangate import _plan_sql
        sql = _plan_sql("postgres", cand.get("baseline_sql") or "")
        params = cand.get("params") or {}
        out, spans, last = [], [], 0
        pos = 0
        for m in PARAM.finditer(sql):
            out.append(sql[last:m.start()])
            pos += m.start() - last
            rep = render_params(m.group(0), params)
            spans.append((pos, pos + len(rep), m.group(1), (m.group(2) or "").strip()))
            out.append(rep)
            pos += len(rep)
            last = m.end()
        out.append(sql[last:])
        return "".join(out), spans

    def _caret(self, cand: dict, text: str) -> tuple[str, int, list] | None:
        m = re.search(r"^LINE (\d+): (.*)\n( *)\^", text, re.M)
        if not m:
            return None
        rendered, spans = self._rendered(cand)
        lines = rendered.split("\n")
        n = int(m.group(1)) - 1
        if n >= len(lines):
            return None
        shown = m.group(2)
        col = len(m.group(3)) - len(f"LINE {m.group(1)}: ")
        lead = 3 if shown.startswith("...") else 0
        piece = shown[lead:].rstrip(".") if shown.endswith("...") else shown[lead:]
        at = lines[n].replace("\t", " ").find(piece[: max(10, min(len(piece), 40))])      # psql shows a tab as a blank
        if at < 0:
            return None
        offset = sum(len(x) + 1 for x in lines[:n]) + at + (col - lead)
        return rendered, offset, spans

    @staticmethod
    def _group(text: str, i: int, step: int) -> int:
        """The index just past the parenthesis group that starts (step 1) or ends (step -1) at `i`."""
        depth, quote = 0, ""
        j = i
        while 0 <= j < len(text):
            ch = text[j]
            if quote:
                quote = "" if ch == quote else quote
            elif ch == "'":
                quote = ch
            elif ch in "()":
                depth += 1 if (ch == "(") == (step == 1) else -1
                if depth == 0:
                    return j + step
            j += step
        return j

    def _side(self, rendered: str, spans: list, pos: int, left: bool) -> dict | None:
        """The operand that ends at (left) or starts at `pos`: {kind: param|column|tuple|expr, text, start, end, any, ...}."""
        if left:
            end = len(rendered[:pos].rstrip())
            if end == 0:
                return None
            if rendered[end - 1] == ")":
                start = self._group(rendered, end - 1, -1) + 1
                m = re.search(r"(?:\b(?:CAST|ANY|ALL|ROW|ARRAY|[\w.]+))?\s*$", rendered[:start], re.I)
                word = m.group(0).strip() if m else ""
                if word and not re.fullmatch(r"(?i)and|or|not|where|on|when|then|else|in|select|by|is|as|having|using|return|values", word):
                    start = m.start()
            else:
                m = re.search(r'(?:[\w$]+|"[^"]+")(?:\.(?:\w+|"[^"]+"))*(?:::[\w ]+?(?:\[\])?)?$', rendered[:end])
                if not m:
                    return None
                start = m.start()
            any_ = False
        else:
            for a, b, name, typ in spans:
                if a <= pos < b:          # the caret of a cast stand-in points at its literal
                    return {"text": rendered[a:b], "start": a, "end": b, "any": False, "kind": "param", "name": name, "type": typ}
            rest = rendered[pos:]
            start = pos + len(rest) - len(rest.lstrip())
            any_ = bool(re.match(r"(?:ANY|ALL|SOME)\s*\(", rendered[start:], re.I))
            if any_:
                start = rendered.index("(", start) + 1
                start += len(rendered[start:]) - len(rendered[start:].lstrip())
            if rendered[start:start + 1] == "(":
                end = self._group(rendered, start, 1)
            else:
                m = re.match(r'(?:CAST\s*\(|[\w$]+\s*\(|(?:[\w$]+|"[^"]+")(?:\.(?:\w+|"[^"]+"))*)', rendered[start:], re.I)
                if not m:
                    return None
                end = start + m.end()
                if m.group(0).endswith("("):
                    end = self._group(rendered, end - 1, 1)
            tail = re.match(r"::[\w ]+?(?:\[\])?(?=[\s),;]|$)", rendered[end:])
            if tail:
                end += tail.end()
        text = rendered[start:end].strip()
        out = {"text": text, "start": start, "end": end, "any": any_}
        for a, b, name, typ in spans:
            if a == start and b == end:
                return {**out, "kind": "param", "name": name, "type": typ}
        if text.startswith("(") and text.endswith(")"):
            inner = text[1:-1]
            parts, depth, cur, quote = [], 0, "", ""
            base = start + 1
            k0 = 0
            for k, ch in enumerate(inner):
                if quote:
                    quote = "" if ch == quote else quote
                elif ch == "'":
                    quote = ch
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                elif ch == "," and depth == 0:
                    parts.append((base + k0, base + k))
                    k0 = k + 1
            parts.append((base + k0, base + len(inner)))
            if len(parts) > 1:
                return {**out, "kind": "tuple", "parts": parts}
        m = re.fullmatch(r'(?:("?)(\w+)\1\.)?("?)(\w+)\3', text)
        if m and not re.fullmatch(r"(?i)null|true|false|now|current_timestamp|current_date", m.group(4)):
            return {**out, "kind": "column", "name": m.group(4), "qualifier": m.group(2) or ""}
        return {**out, "kind": "expr"}

    def _element(self, rendered: str, spans: list, a: int, b: int) -> dict | None:
        seg = rendered[a:b]
        lead = len(seg) - len(seg.lstrip())
        return self._side(rendered[:b].rstrip() + " ", spans, a + lead, False) if seg.strip() else None

    def _retype_operand(self, cand: dict, op: dict, typ: str, why: str) -> dict | None:
        if op is None or typ in ("unknown", "") or op["kind"] not in ("param", "column"):
            return None
        if op["kind"] == "param":
            if op.get("type") and pg_type_name(op["type"]) == pg_type_name(typ):
                return None
            return self.stand_in(cand, op["name"], typ, neutral(typ, "postgres"), why)
        name, qual = op["name"], op.get("qualifier") or ""
        tables = owner_tables(cand.get("baseline_sql") or "", "postgres", name, qual) or []
        if not tables:
            t = _table_aliases(cand.get("baseline_sql") or "").get(qual.lower()) if qual else None
            tables = [t] if t else [x for x in cand.get("tables") or [] if name.lower() in columns_of(self.defs.get(self.key(x)) or {})]
        have = [t for t in dict.fromkeys(self.key(t) for t in tables) if name.lower() in columns_of(self.defs.get(t) or {})]
        if len(have) != 1:
            return None
        return self.retype_column(self.defs[have[0]]["name"], name, typ, why)

    def _compare(self, cand: dict, left: dict | None, right: dict | None, lt: str, rt: str, op: str, rendered: str, spans: list) -> dict | None:
        """One side of a refused comparison retyped to the other's type: a stand-in first, then a column the code
        compares with its own cast or expression, then a text column (the inferred default)."""
        if left and right and left["kind"] == "tuple" and right["kind"] == "tuple" and len(left["parts"]) == len(right["parts"]):
            for (la, lb), (ra, rb) in zip(left["parts"], right["parts"]):
                le, re_ = self._element(rendered, spans, la, lb), self._element(rendered, spans, ra, rb)
                for side, other in ((re_, lt), (le, rt)):
                    if side and side["kind"] == "param" and pg_type_name(side.get("type") or "") in (lt, rt) and \
                            pg_type_name(side.get("type") or "") != other:
                        rep = self._retype_operand(cand, side, other, f"compared ({op}) with a {other}")
                        if rep:
                            return rep
                for side, mine, other in ((le, lt, rt), (re_, rt, lt)):
                    if side and side["kind"] == "column":
                        have = self._column_type(cand, side)
                        if have and pg_type_name(have) == mine and mine in ("text", "varchar"):
                            rep = self._retype_operand(cand, side, other, f"compared ({op}) with a {other}")
                            if rep:
                                return rep
            return None
        for side, other in ((right, lt), (left, rt)):
            if side and side["kind"] == "param":
                want = other[:-2] if side.get("any") and other.endswith("[]") else other
                want = want + "[]" if side.get("any") and not want.endswith("[]") else want
                rep = self._retype_operand(cand, side, want, f"compared ({op}) with a {other}")
                if rep:
                    return rep
        for side, mine, other, facing in ((left, lt, rt, right), (right, rt, lt, left)):
            if not side or side["kind"] != "column":
                continue
            if facing and facing["kind"] == "expr" or mine in ("text", "varchar") or (mine.endswith("[]") and right and right.get("any")):
                rep = self._retype_operand(cand, side, other, f"compared ({op}) with a {other}")
                if rep:
                    return rep
        return None

    def _column_type(self, cand: dict, col: dict) -> str:
        tables = owner_tables(cand.get("baseline_sql") or "", "postgres", col["name"], col.get("qualifier") or "") or []
        for t in tables:
            got = columns_of(self.defs.get(self.key(t)) or {}).get(col["name"].lower())
            if got:
                return got.split()[0]
        return ""

    def _postgres(self, cand: dict, text: str) -> dict | None:
        m = re.search(r'column "?(?:(\w+)\.)?([\w]+)"? does not exist', text)
        if m and "of relation" not in text:
            return self.add_column(cand, m.group(2), qualifier=m.group(1) or "")
        m = re.search(r'column "(\w+)" of relation "([\w.]+)" does not exist', text)
        if m:
            return self.add_column(cand, m.group(1), table=m.group(2))
        m = re.search(r'relation "([\w.]+)" does not exist', text)
        if m and "." in m.group(1):
            return self.table_copy(cand, m.group(1))
        m = re.search(r'invalid input syntax for type (\w[\w ]*?): "([^"]*)"', text)
        if m:
            name = self._param_by_value(cand, m.group(2))
            if name:
                typ = pg_type_name(m.group(1))
                return self.stand_in(cand, name, typ, neutral(typ, "postgres"), f"the server could not read its stand-in as {typ}")
            return None
        m = re.search(r'value "(-?\d+)" is out of range for type (\w+)', text)
        if m:
            name = self._param_by_value(cand, m.group(1))
            top = {"smallint": 32767, "integer": 2147483647, "int": 2147483647}.get(m.group(2).lower())
            if name and top:
                return self.stand_in(cand, name, None, top if not m.group(1).startswith("-") else -top,
                                     f"its range bound does not fit a {m.group(2)}")
            return None
        where = self._caret(cand, text)
        if where is None:
            return None
        rendered, at, spans = where
        m = re.search(r"operator does not exist: (.+?) ([-<>=!~*+/%&|#@?^]+) (.+?)$", text, re.M)
        if m:
            lt, op, rt = pg_type_name(m.group(1)), m.group(2), pg_type_name(m.group(3))
            k = rendered.find(op, at)
            if k < 0 or k - at > 40:
                return None
            left = self._side(rendered, spans, k, True)
            right = self._side(rendered, spans, k + len(op), False)
            if op in ("->>", "->", "#>", "#>>", "?", "?|", "?&", "@>", "<@") and lt in ("text", "varchar"):
                return self._retype_operand(cand, left, "jsonb", f"the code applies {op} to it")
            return self._compare(cand, left, right, lt, rt, op, rendered, spans)
        m = re.search(r"op ANY/ALL \(array\) requires array on right side", text)
        if m:
            k = rendered.upper().find("ANY", at)
            k = k if k >= 0 else rendered.upper().find("ALL", at)
            if k < 0 or k - at > 40:
                return None
            arg = self._side(rendered, spans, rendered.index("(", k) + 1, False)
            if arg and arg["kind"] == "param" and not (arg.get("type") or "").endswith("[]"):
                return self._retype_operand(cand, arg, (pg_type_name(arg.get("type") or "") or "text") + "[]", "compared with = ANY(...)")
            return None
        m = re.search(r"function ([\w.]+)\((.*?)\) does not exist", text)
        if m:
            fn = m.group(1).split(".")[-1].lower()
            k = rendered.lower().find(fn, at)
            if k < 0 or k - at > 40:
                return None
            open_ = rendered.find("(", k)
            arg_at = open_ + 1
            named = re.match(r"\s*(?:\w+\s*=>|epoch\s+FROM|\w+\s+FROM)\s*", rendered[arg_at:], re.I)
            if named:
                arg_at += named.end()
            arg = self._side(rendered, spans, arg_at, False)
            types = [pg_type_name(x.split("=>")[-1]) for x in m.group(2).split(",")]
            argt = types[-1] if fn in ("extract", "date_part") else types[0]
            want = ("integer" if fn == "make_interval" and "secs" not in m.group(2) else
                    "double precision" if fn == "make_interval" else
                    "bigint" if "advisory" in fn else
                    "timestamptz" if fn in ("extract", "date_part", "date_trunc") else
                    argt + "[]" if fn in ("unnest", "cardinality", "array_length", "array_to_string", "array_position", "array_positions",
                                          "array_upper", "array_lower", "array_ndims", "array_dims") and not argt.endswith("[]") else
                    "jsonb" if fn.startswith("jsonb_") else "json" if fn.startswith("json_") else "")
            if want:
                return self._retype_operand(cand, arg, want, f"passed to {fn}()")
            return None
        m = re.search(r"argument of (NOT|AND|OR|CASE/WHEN|WHERE|HAVING|JOIN/ON) must be type boolean, not type (\w+)", text)
        if m:
            k = at
            if m.group(1) == "NOT" and rendered[at:at + 3].upper() == "NOT":
                k = at + 3
            return self._retype_operand(cand, self._side(rendered, spans, k, False), "boolean", f"used as a condition ({m.group(1)})")
        m = re.search(r"COALESCE types (.+?) and (.+?) cannot be matched", text)
        if m:
            a, b = pg_type_name(m.group(1)), pg_type_name(m.group(2))
            k = rendered.upper().rfind("COALESCE(", 0, at + 1)
            if k < 0:
                return None
            first = self._side(rendered, spans, k + len("COALESCE("), False)
            second = self._side(rendered, spans, rendered.index(",", first["end"]) + 1, False) if first and "," in rendered[first["end"]:first["end"] + 3] else None
            if second and second["kind"] == "param":
                return self._retype_operand(cand, second, a, f"COALESCE's other argument is a {a}")
            if first and b not in ("unknown",):
                return self._retype_operand(cand, first, "bigint" if b == "integer" else b, f"COALESCE gives it a {b} default")
            return None
        m = re.search(r'column "(\w+)" is of type (.+?) but expression is of type (.+?)$', text, re.M)
        if m:
            arg = self._side(rendered, spans, at, False)
            if arg and arg["kind"] == "param":
                typ = pg_type_name(m.group(2))
                return self._retype_operand(cand, arg, typ, f"written to column {m.group(1)} of type {typ}")
        return None


def settings_of(cfg: dict | None) -> int:
    """`[baseline] plan_repair_rounds`: repairs per statement (0 = off)."""
    try:
        v = int((cfg or {}).get("plan_repair_rounds", DEFAULT_ROUNDS))
    except (TypeError, ValueError):
        v = DEFAULT_ROUNDS
    return max(v, 0)
