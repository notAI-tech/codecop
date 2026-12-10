"""The migration kind's measurement, in the PostgreSQL sandbox of the transaction kind (kinds/transaction/sandbox.py).

For one migration file: the schema as it is before the file (the earlier migration files replayed in order, or the
tables the product builds from the repository's definitions), the tables it touches filled with generated rows at two
or more sizes, and then, on a copy of that database each time, the file applied as its tool applies it and as the safe
form, while sessions keep writing to and reading from each table. What is measured is the longest time one of those
statements took while the migration ran. Only SQL text from migration files reaches the server.

The same-result check reads the catalog of both copies inside the server (columns, defaults, constraints with their
validity, index definitions, enum labels, row counts): equal, not empty, and no invalid index, or it did not hold.
"""

from __future__ import annotations

import re
import statistics
import subprocess
import threading
import time

EXTENSIONS = ("pgcrypto", "uuid-ossp", "citext", "pg_trgm", "btree_gin", "btree_gist", "hstore", "unaccent", "ltree")
NOT_SYSTEM = "n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_toast'"
CATALOG = (
    "SELECT 'column', c.oid::regclass::text, a.attnum::text, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull::text, "
    "coalesce(pg_get_expr(d.adbin, d.adrelid), ''), a.attidentity::text, a.attgenerated::text "
    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 "
    "AND NOT a.attisdropped LEFT JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum "
    f"WHERE c.relkind IN ('r', 'p', 'v', 'm') AND {NOT_SYSTEM}",
    "SELECT 'constraint', c.conrelid::regclass::text, c.conname, c.contype::text, c.convalidated::text, pg_get_constraintdef(c.oid) "
    f"FROM pg_constraint c JOIN pg_namespace n ON n.oid = c.connamespace WHERE {NOT_SYSTEM}",
    "SELECT 'index', i.indrelid::regclass::text, i.indexrelid::regclass::text, pg_get_indexdef(i.indexrelid), i.indisvalid::text, "
    "i.indisunique::text, i.indisprimary::text FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
    f"JOIN pg_namespace n ON n.oid = c.relnamespace WHERE {NOT_SYSTEM}",
    "SELECT 'enum', t.typname, e.enumsortorder::text, e.enumlabel FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid",
    "SELECT 'trigger', t.tgrelid::regclass::text, t.tgname, pg_get_triggerdef(t.oid) FROM pg_trigger t WHERE NOT t.tgisinternal",
)


class LabError(Exception):
    """A step that could not be done: `code` names it (history, schema, table, rows), `detail` what PostgreSQL said."""

    def __init__(self, code: str, detail: str, **facts):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail, self.facts = code, detail[:300], facts


def err_text(e: Exception) -> str:
    info = e.args[0] if e.args and isinstance(e.args[0], dict) else {}
    return (f"{info.get('C', '')} {info.get('M', '')}".strip() or f"{type(e).__name__}: {e}")[:300]


def value_expr(typ: str, typtype: str, k: str, nullable: bool) -> str | None:
    """The generated value of a column of this type for row number `k` (an SQL expression); None: not generated."""
    t = typ.lower()
    if typtype == "e":
        return f"(enum_range(NULL::{typ}))[1 + (({k}) % array_length(enum_range(NULL::{typ}), 1))]"
    if t.endswith("[]"):
        return f"'{{}}'::{typ}"
    if t.startswith("smallint"):
        return f"(({k}) % 30000)"
    if re.match(r"integer|bigint|oid\b", t):
        return f"({k})"
    m = re.match(r"numeric\((\d+),\s*(\d+)\)", t)
    if m:
        return f"(({k}) % {10 ** min(max(int(m.group(1)) - int(m.group(2)), 1), 9)})"
    if re.match(r"numeric|double precision|real", t):
        return f"({k})"
    m = re.match(r"(?:character varying|character|bpchar)\((\d+)\)", t)
    if m:
        return f"right('v' || ({k}), {int(m.group(1))})"
    if re.match(r"text|character varying|character\b|citext|name\b", t):
        return f"('v' || ({k}))::{typ}"
    if t == "uuid":
        return f"md5(({k})::text)::uuid"
    if t == "boolean":
        return f"(({k}) % 2 = 0)"
    if t.startswith("timestamp"):
        return f"(timestamp '2020-01-01' + ({k}) * interval '1 second')::{typ}"
    if t == "date":
        return f"(date '2020-01-01' + (({k}) % 3650))"
    if t.startswith("time"):
        return f"(time '00:00' + (({k}) % 86400) * interval '1 second')::{typ}"
    if t.startswith("interval"):
        return f"((({k}) % 1000) * interval '1 second')"
    if t in ("json", "jsonb"):
        return f"'{{}}'::{typ}"
    if t == "bytea":
        return f"decode(md5(({k})::text), 'hex')"
    if t in ("inet", "cidr"):
        return f"'10.0.0.0/8'::{typ}"
    if t == "tsvector":
        return f"to_tsvector('simple', 'v' || ({k}))"
    return "NULL" if nullable else None


class Probe(threading.Thread):
    """One session that runs one statement again and again and keeps when each started and ended."""

    def __init__(self, lab: "Lab", db: str, table: str, role: str, sql: str):
        super().__init__(daemon=True)
        self.lab, self.db, self.table, self.role, self.sql = lab, db, table, role, sql
        self.halt = threading.Event()
        self.samples: list[tuple[float, float]] = []
        self.errors, self.last_error = 0, ""

    def run(self) -> None:
        try:
            c = self.lab.connect(self.db)
        except Exception as e:      # noqa: BLE001
            self.errors, self.last_error = 1, err_text(e)
            return
        try:
            while not self.halt.is_set():
                t0 = time.monotonic()
                try:
                    c.run(self.sql)
                except Exception as e:      # noqa: BLE001 -- the wait is real whatever the statement then says
                    self.errors += 1
                    self.last_error = err_text(e)
                self.samples.append((t0, time.monotonic()))
                self.halt.wait(self.lab.think_s)
        finally:
            try:
                c.close()
            except Exception:       # noqa: BLE001
                pass

    def longest(self, start: float, end: float) -> tuple[float, float, int]:
        """(longest ms of a statement that overlaps [start, end], longest ms before start, statements before start)."""
        during = [b - a for a, b in self.samples if b >= start and a <= end]
        before = [b - a for a, b in self.samples if b < start]
        return max(during, default=0.0) * 1000, max(before, default=0.0) * 1000, len(before)


class Lab:
    def __init__(self, sb, settings: dict, log=None):
        self.sb, self.st, self.log = sb, settings, log or (lambda s: None)
        self.n = 0
        self.think_s = float(settings["think_ms"]) / 1000.0
        self.file_copy = int(str(sb.version or "0").split(".")[0] or 0) >= 15

    def connect(self, name: str):
        import pg8000.native
        return pg8000.native.Connection(user="postgres", host=self.sb.host, port=self.sb.port, database=name,
                                        timeout=int(self.st["statement_timeout_s"]))

    def _admin(self, sql: str) -> None:
        c = self.connect("postgres")
        try:
            c.run(sql)
        finally:
            c.close()

    def create(self, template: str = "") -> str:
        self.n += 1
        name = f"mg{self.n}"
        self._admin(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        self._admin(f"CREATE DATABASE {name}" + (f" TEMPLATE {template}" + (" STRATEGY FILE_COPY" if self.file_copy else "") if template else ""))
        if template:        # the copy is written out before anything is timed on it: a run beside the flush of its own copy stalls
            try:
                subprocess.run([self.sb.runtime, "exec", self.sb.name, "sync"], capture_output=True, timeout=300)
            except (OSError, subprocess.SubprocessError):
                pass
        return name

    def drop(self, name: str) -> None:
        try:
            self._admin(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        except Exception:       # noqa: BLE001
            pass

    # -- the schema before the migration ---------------------------------------------------------------------------
    def prepare(self, name: str, history: list, creates: list[str]) -> None:
        c = self.connect(name)
        try:
            for ext in EXTENSIONS:
                try:
                    c.run(f'CREATE EXTENSION IF NOT EXISTS "{ext}"')
                except Exception:       # noqa: BLE001 -- an image without it: a file that needs it then says so itself
                    pass
            for f in history:
                for st in f.statements:
                    if not st.sql:
                        continue
                    try:
                        c.run(st.sql)
                    except Exception as e:      # noqa: BLE001
                        if re.match(r"(?i)\s*CREATE\s+EXTENSION\b", st.sql):
                            continue
                        raise LabError("history", err_text(e), file=f.path, line=st.line) from None
            for sql in creates:
                try:
                    c.run(sql)
                except Exception as e:      # noqa: BLE001
                    raise LabError("schema", err_text(e)) from None
            try:
                c.run("COMMIT")         # a history file may have left its own BEGIN open
            except Exception:       # noqa: BLE001
                pass
        finally:
            c.close()

    def columns(self, c, table: str) -> list[dict]:
        try:
            rows = c.run("SELECT a.attname, format_type(a.atttypid, a.atttypmod), t.typtype::text, a.attnotnull, a.attidentity::text, "
                         "a.attgenerated::text FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid "
                         f"WHERE a.attrelid = '{table}'::regclass AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum")
        except Exception as e:      # noqa: BLE001
            raise LabError("table", err_text(e), table=table) from None
        return [{"name": r[0], "type": r[1], "typtype": r[2], "not_null": bool(r[3]), "identity": r[4], "generated": r[5]} for r in rows]

    def primary_key(self, name: str, table: str) -> list[str]:
        c = self.connect(name)
        try:
            return [r[0] for r in c.run("SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey) "
                                        f"WHERE i.indrelid = '{table}'::regclass AND i.indisprimary ORDER BY array_position(i.indkey::int2[], a.attnum)")]
        except Exception:       # noqa: BLE001 -- no key read: the probes use the table's first rows
            return []
        finally:
            c.close()

    def table_columns(self, name: str, table: str) -> list[dict]:
        c = self.connect(name)
        try:
            return self.columns(c, table)
        finally:
            c.close()

    def fill(self, name: str, plan: list[dict]) -> None:
        """plan: [{table, rows, refs{column: rows of the table it references}}], referenced tables first."""
        c = self.connect(name)
        try:
            c.run("SET session_replication_role = replica")      # foreign keys are not checked while the rows are generated
            for t in plan:
                names, exprs = [], []
                refs = {k.lower(): v for k, v in (t.get("refs") or {}).items()}
                for col in self.columns(c, t["table"]):
                    if col["generated"] or col["identity"] == "a":
                        continue
                    k = f"1 + (i % {int(refs[col['name'].lower()])})" if col["name"].lower() in refs else "i"
                    v = value_expr(col["type"], col["typtype"], k, not col["not_null"])
                    if v is None:
                        raise LabError("rows", f"no rows are generated for a column of type {col['type']}", table=t["table"])
                    names.append('"' + col["name"].replace('"', '""') + '"')
                    exprs.append(v)
                try:
                    c.run(f"INSERT INTO {t['table']} ({', '.join(names)}) SELECT {', '.join(exprs)} "
                          f"FROM generate_series(1, {int(t['rows'])}) i ON CONFLICT DO NOTHING")
                    got = int(c.run(f"SELECT count(*) FROM {t['table']}")[0][0])
                except Exception as e:      # noqa: BLE001
                    raise LabError("rows", err_text(e), table=t["table"]) from None
                if got < int(t["rows"]) * 0.9:
                    raise LabError("rows", f"only {got:,} of {int(t['rows']):,} generated rows fit the table's unique keys", table=t["table"])
                t["loaded"] = got
            c.run("RESET session_replication_role")
            for t in plan:
                c.run(f"VACUUM (ANALYZE) {t['table']}")
            c.run("CHECKPOINT")
        finally:
            c.close()

    # -- one run -----------------------------------------------------------------------------------------------------
    @staticmethod
    def apply(c, steps: list[tuple[str, str]], wrap: bool) -> None:
        in_tx = False
        try:
            for step in steps:
                kind, sql = step[0], step[1]
                if kind == "tx" and wrap:
                    if not in_tx:
                        c.run("BEGIN")
                        in_tx = True
                    c.run(sql)
                    continue
                if in_tx:
                    c.run("COMMIT")
                    in_tx = False
                if kind == "batch":
                    idle = 0
                    while True:
                        c.run(sql)
                        if c.row_count:
                            idle = 0
                        elif not c.run(step[2]):
                            break
                        else:
                            idle += 1
                            if idle > 20:
                                raise RuntimeError("the fill in batches made no progress while rows were left")
                else:
                    c.run(sql)
            if in_tx:
                c.run("COMMIT")
        except Exception:
            try:
                c.run("ROLLBACK")
            except Exception:       # noqa: BLE001
                pass
            raise

    def run(self, name: str, steps: list[tuple[str, str]], wrap: bool, targets: dict[str, dict]) -> dict:
        """Apply `steps` while each target table is written to and read from. targets: {key: {table, column}}."""
        c = self.connect(name)
        probes: list[Probe] = []
        t0 = t1 = time.monotonic()
        error = ""
        try:
            for t in targets.values():
                c.run(f"SELECT count(*) FROM {t['table']}")         # the copy's pages read once before anything is timed
            for key, t in targets.items():
                col = '"' + t["column"].replace('"', '""') + '"' if t.get("column") else ""
                for j in range(int(self.st["probes"])):
                    # one row by its primary key: a probe that scans would cross the dead rows a backfill leaves
                    row = ""
                    if t.get("key"):
                        keys = ['"' + k.replace('"', '""') + '"' for k in t["key"]]
                        got = c.run(f"SELECT {', '.join(f'quote_literal({k}::text)' for k in keys)} FROM {t['table']} OFFSET {j * 50} LIMIT 1")
                        row = " AND ".join(f"{k} = {v}" for k, v in zip(keys, got[0])) if got else ""
                    at = row or f"ctid = (SELECT ctid FROM {t['table']} OFFSET {j * 50} LIMIT 1)"
                    write = f"UPDATE {t['table']} SET {col} = {col} WHERE {at}" if col else f"DELETE FROM {t['table']} WHERE false"
                    read = f"SELECT 1 FROM {t['table']} WHERE {row}" if row else f"SELECT 1 FROM {t['table']} LIMIT 1"
                    probes += [Probe(self, name, key, "write", write), Probe(self, name, key, "read", read)]
            for p in probes:
                p.start()
            time.sleep(float(self.st["idle_s"]))
            t0 = time.monotonic()
            try:
                self.apply(c, steps, wrap)
            finally:
                t1 = time.monotonic()
        except Exception as e:      # noqa: BLE001
            error = err_text(e)
        finally:
            for p in probes:
                p.halt.set()
            for p in probes:
                p.join(timeout=float(self.st["statement_timeout_s"]))
            c.close()
        out = {"ok": not error, "error": error, "migration_ms": round((t1 - t0) * 1000, 1), "tables": {}}
        for key in targets:
            row = {"write_ms": 0.0, "read_ms": 0.0, "idle_ms": 0.0, "idle_statements": 0, "probe_errors": 0}
            for p in probes:
                if p.table != key:
                    continue
                during, before, n = p.longest(t0, t1)
                row[f"{p.role}_ms"] = round(max(row[f"{p.role}_ms"], during), 1)
                row["idle_ms"] = round(max(row["idle_ms"], before), 1)
                row["idle_statements"] += n
                row["probe_errors"] += p.errors
                if p.last_error:
                    row["probe_error"] = p.last_error
            out["tables"][key] = row
        return out

    def snapshot(self, name: str, tables: list[str]) -> dict:
        """{lines, invalid, error}: the catalog as sorted lines; `lines` None when it could not be read whole."""
        try:
            c = self.connect(name)
        except Exception as e:      # noqa: BLE001
            return {"lines": None, "invalid": None, "error": err_text(e)}
        try:
            lines = []
            for q in CATALOG:
                lines += ["|".join("" if v is None else str(v) for v in row) for row in c.run(q)]
            for t in tables:
                lines.append(f"rows|{t}|{c.run(f'SELECT count(*) FROM {t}')[0][0]}")
            invalid = int(c.run("SELECT count(*) FROM pg_index WHERE NOT indisvalid")[0][0])
            return {"lines": sorted(lines), "invalid": invalid, "error": ""}
        except Exception as e:      # noqa: BLE001
            return {"lines": None, "invalid": None, "error": err_text(e)}
        finally:
            c.close()


def same_schema(a: dict | None, b: dict | None) -> dict:
    """{held, compared, differed, basis}. It holds only when both catalogs were read, hold lines, are equal, and the safe
    form left no invalid index. A catalog that is empty or could not be read never holds."""
    la, lb = (a or {}).get("lines"), (b or {}).get("lines")
    if not la or not lb or not any(x.startswith("column|") for x in la) or not any(x.startswith("column|") for x in lb):
        return {"held": None, "compared": 0, "differed": 0, "basis": "the catalog could not be read after one of the two runs"}
    diff = set(la) ^ set(lb)
    invalid = int((b or {}).get("invalid") or 0)
    held = not diff and invalid == 0 and len(la) == len(lb)
    return {"held": held, "compared": max(len(la), len(lb)), "differed": len(diff) + invalid,
            "basis": (f"{len(la)} catalog lines (columns, constraints, indexes, enums, row counts), {invalid} invalid indexes"
                      if held else f"the catalogs differ in {len(diff)} lines, {invalid} invalid indexes"),
            "sample": sorted(diff)[:6]}


def _mid(xs: list[float]) -> float:
    return float(statistics.median(xs)) if xs else 0.0


def measure(lab: Lab, job: dict) -> dict:
    """job: {history, creates, written, safe, wrap, targets{key: {table, sizes[]}}, parents[{table, rows}],
    refs{key: {column: parent key or table}}, mentioned}. Returns {levels: [{rows{key}, written[], safe[], same}], error}."""
    st = lab.st
    out: dict = {"levels": [], "error": None}
    base = lab.create()
    try:
        try:
            lab.prepare(base, job.get("history") or [], job.get("creates") or [])
            targets = {}
            for key, t in job["targets"].items():
                cols = lab.table_columns(base, t["table"])
                free = [c["name"] for c in cols if not c["generated"] and c["identity"] != "a"
                        and not re.search(rf"(?i)(?<![\w]){re.escape(c['name'])}(?![\w])", job.get("mentioned") or "")]
                targets[key] = {"table": t["table"], "column": free[0] if free else "", "key": lab.primary_key(base, t["table"])}
        except LabError as e:
            out["error"] = {"code": e.code, "detail": e.detail, **e.facts}
            return out
        safe = []
        for step in job.get("safe") or []:      # a batch step addresses rows by the table's primary key (ctid without one)
            m = re.match(r"\s*UPDATE\s+(\S+)", step[1]) if "«key»" in step[1] else None
            t = next((t for t in targets.values() if m and t["table"] == m.group(1)), None)
            cols = ", ".join('"' + k.replace('"', '""') + '"' for k in (t or {}).get("key") or []) or "ctid"
            safe.append((step[0], step[1].replace("«key»", cols), *step[2:]))
        levels = max(len(t["sizes"]) for t in job["targets"].values())
        for level in range(levels):
            rows = {key: int(t["sizes"][min(level, len(t["sizes"]) - 1)]) for key, t in job["targets"].items()}
            plan = [{"table": p["table"], "rows": int(p["rows"])} for p in job.get("parents") or []]
            for key, t in job["targets"].items():
                refs = {}
                for col, parent in (job.get("refs") or {}).get(key, {}).items():
                    refs[col] = rows[parent] if parent in rows else next(int(p["rows"]) for p in job["parents"] if p["table"] == parent)
                plan.append({"table": t["table"], "rows": rows[key], "refs": refs})
            seed = lab.create(base)
            rec = {"rows": rows, "written": [], "safe": [], "same": None}
            try:
                try:
                    lab.fill(seed, plan)
                except LabError as e:
                    out["error"] = {"code": e.code, "detail": e.detail, **e.facts}
                    return out
                written = [("tx", s) for s in job["written"]]
                warm = lab.create(seed)
                first = lab.run(warm, written, job["wrap"], targets)        # the warm-up run: never timed
                lab.drop(warm)
                if not first["ok"]:
                    out["error"] = {"code": "apply", "detail": first["error"]}
                    return out
                snap_a = snap_b = None
                for _ in range(int(st["runs"])):
                    a = lab.create(seed)
                    rec["written"].append(lab.run(a, written, job["wrap"], targets))
                    snap_a = lab.snapshot(a, [t["table"] for t in targets.values()])
                    lab.drop(a)
                    if safe:
                        b = lab.create(seed)
                        rec["safe"].append(lab.run(b, safe, job["wrap"], targets))
                        snap_b = lab.snapshot(b, [t["table"] for t in targets.values()])
                        lab.drop(b)
                if safe:
                    rec["same"] = same_schema(snap_a, snap_b)
            finally:
                lab.drop(seed)
            out["levels"].append(rec)
            lab.log(f"migration: {job.get('file', '')}: " + ", ".join(
                f"{key} {rows[key]:,} rows: wait {_mid([r['tables'][key]['write_ms'] for r in rec['written']]):,.0f} ms"
                + (f" -> {_mid([r['tables'][key]['write_ms'] for r in rec['safe']]):,.0f} ms" if rec["safe"] else "")
                for key in targets))
    finally:
        lab.drop(base)
    return out
