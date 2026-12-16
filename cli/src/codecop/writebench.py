"""Benchmark one write candidate (writes.py) on a loaded sandbox: values, baseline, variants, same final state.

Every run leaves the sandbox's rows as they were:

  PostgreSQL  each run is `BEGIN; EXPLAIN (ANALYZE, BUFFERS, WAL) <write>; ROLLBACK`: rows scanned and pages touched by
              the plan's nodes, rows changed (the ModifyTable's input), WAL bytes, time. The final state is read inside a
              transaction of its own: after the write, a hash of every written table's rows (columns a default fills
              from a sequence, a clock or a random generator left out: they differ from run to run by design) and of
              the RETURNING output, then ROLLBACK.
  SQLite      the same through a writable measuring connection: BEGIN, the write, its pages and full-scan steps, the
              final-state hash, ROLLBACK.
  ClickHouse  no transactions: an INSERT runs into an empty copy of the table (`CREATE TABLE ... AS`), a mutation
              (`ALTER TABLE ... UPDATE / DELETE`, a lightweight DELETE) on a full copy; rows and bytes read and written,
              time, from system.query_log; the copy is dropped after.

Values (writes.py `slots`) are chosen here, once per candidate, from the sandbox's rows: a WHERE value from rows that
meet the write's other conditions (`probe_sql`), tried on up to `probe_rows` rows until the write changes one; a written
value copied from a row of the table, a fresh one for a column that holds one value per row. The record has the shape
bench.bench_candidate returns, with `baseline.write` holding what only a write has.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone

from .engines.base import Measurement, QueryError, SandboxError
from . import writes as W
from .sqlcut import for_display

PG_VOLATILE_DEFAULT = re.compile(r"nextval|now\(|clock_timestamp|statement_timestamp|transaction_timestamp|current_timestamp|"
                                 r"localtimestamp|current_date|random|uuid|gen_random", re.I)
MARK = "@@codecopw@@"
ZERO_ROWS_COMPARED = "not compared: the write changed no row on the sandbox's data, so the final states compare nothing"


def bench_write(sb, cand: dict, runs: int, log=lambda msg: None, on_event=lambda name, label, counts: None,
                settings: dict | None = None, floors: tuple[int, int] = (0, 0), pinned: dict | None = None) -> dict:
    """`pinned`: column -> value the write's rows must hold (the large tenant's owner value, tenantcurve.py): its WHERE values
    come from rows holding it, and a value for that column is that value."""
    engine = getattr(sb, "engine", "") or ("postgres" if hasattr(sb, "_psql") else "")
    cfg = W.settings_of(settings)
    impl = {"postgres": PgWrites, "sqlite": SqliteWrites, "clickhouse": ChWrites}.get(engine)
    out = {"finding": cand["finding"], "baseline": Measurement(ok=False).to_dict(), "variants": [], "write": True}
    if impl is None:
        out["baseline"]["error"] = f"writes are not benchmarked on {engine or 'this engine'}"
        return out
    w = impl(sb, cand, cfg, log)
    w.pinned = {str(k).lower(): v for k, v in (pinned or {}).items()}
    try:
        base = w.baseline(runs)
    except QueryError as e:         # anything the server refused before a measurement (QueryError is a SandboxError: first)
        base = {"ok": False, "error": str(e)[:1500], "write": {"stage": w.stage}}
    out["baseline"] = base
    on_event("baseline", f"{cand['finding']} write baseline {'measured' if base.get('ok') else 'failed'}",
             {"finding": cand["finding"], "ok": bool(base.get("ok")), "read_rows": base.get("read_rows"), "read_bytes": base.get("read_bytes"),
              "duration_ms": base.get("duration_ms"), "variants": len(cand.get("variants") or [])})
    if not base.get("ok"):
        log(f"{cand['finding']}: [red]write baseline failed[/red] ({w.stage}) {str(base.get('error'))[:200]}")
        return out
    wd = base.get("write") or {}
    log(f"{cand['finding']} ({wd.get('kind')}): changed {wd.get('affected_rows', 0):,} rows, scanned {base.get('read_rows', 0):,}, "
        f"{base.get('read_bytes', 0) // 1024} kB of pages" + (f", WAL {wd['wal_bytes']:,} B" if wd.get("wal_bytes") is not None else ""))
    from .bench import verdict
    bm = _as_measurement(base)
    changed = int(wd.get("affected_rows") or 0)
    for i, v in enumerate(cand.get("variants") or []):
        rec = {"index": i, "kind": v.get("kind"), "setup_error": "", "storage_delta_bytes": 0, "setup_s": 0.0, "rule": v.get("rule"),
               "changed_rows": changed}
        try:
            m, same, compared = w.variant(v, runs)
        except QueryError as e:
            rec.update(verdict="failed", reason=f"setup failed: {str(e)[:240]}", measurement=None, setup_error=str(e)[:500])
            out["variants"].append(rec)
            continue
        if not changed and same is True:
            # a write that changed no row: both final states are the untouched table, so the check compared nothing, and
            # the plan of a write with nothing to do is not the plan of one that does (winrules.ZERO_ROW_WRITE)
            same, compared = None, ZERO_ROWS_COMPARED
        vm = _as_measurement(m)
        rec["verdict"], rec["reason"] = verdict(bm, vm, v.get("same_results", True), False, floors[0], floors[1], match=same,
                                                why=compared if same is None else "", pages_decide=getattr(sb, "pages_decide", False),
                                                # a write returns no rows: its sameness is the final table state, shown or not
                                                empty_shown=same is True)
        if same is False:
            rec["reason"] = f"the final table state differs from the baseline's ({compared})"
        rec.update(compared=compared, results_match=same, measurement=m, same_final_state=same)
        out["variants"].append(rec)
        log(f"{cand['finding']} variant {i + 1} ({v.get('kind')}): {rec['verdict']}: {rec['reason'][:200]}")
    return out


def _as_measurement(d: dict) -> Measurement:
    return Measurement(ok=bool(d.get("ok")), error=d.get("error") or "", read_rows=int(d.get("read_rows") or 0),
                       read_bytes=int(d.get("read_bytes") or 0), result_rows=int(d.get("result_rows") or 0),
                       duration_ms=float(d.get("duration_ms") or 0), result_hash=d.get("result_hash") or "")


# ---------------------------------------------------------------------------- values

def _fresh(value, typ: str, k: int):
    t = (typ or "").lower()
    if t == "uuid" or (isinstance(value, str) and re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", value or "")):
        return str(uuid.UUID(int=(0xF0F0 << 112) + k))
    if re.match(r"^(?:small|big)?int|^integer|^numeric|^decimal|^serial|^bigserial|^int\d|^u?int", t) or isinstance(value, int) and not isinstance(value, bool):
        return 900_000_000 + k
    if t.startswith("bytea"):
        # a binary value stays one: PostgreSQL reads a bytea from text as `\x` hex, so the suffix is hex too
        head = value[2:] if isinstance(value, str) and re.fullmatch(r"\\x(?:[0-9a-fA-F]{2})*", value) else b"codecop".hex()
        return "\\x" + head + f"{k:08x}"
    if value is None:
        return f"codecop-new-{k}"
    return f"{value}-codecop{k}"


def _default(typ: str, clock: str):
    t = (typ or "").lower().strip()
    if t.endswith("[]"):
        return []
    if re.match(r"^(?:small|big)?int|^integer|^numeric|^decimal|^real|^double|^float|^u?int|^float", t):
        return 1
    if t.startswith("bool"):
        return True
    if t == "uuid":
        return "00000000-0000-4000-8000-000000000001"
    if t.startswith(("timestamp", "date", "datetime")):
        return clock or "2026-01-01 00:00:00"
    if t.startswith("interval"):
        return "1 day"
    if t in ("json", "jsonb"):
        return {}
    # "qopt": a neutral text value, kept from before the rename (formerly qopt) so the data stays the same
    return "qopt"


def choose_values(cand: dict, types: dict[str, str], rows_of, fresh_base: dict[str, int], clock: str, cfg: dict,
                  probe_rows: list[dict] | None = None, probe_index: int = 0, pinned: dict | None = None) -> tuple[dict, dict]:
    """$n -> value, and how each was chosen. `rows_of(table) -> list of rows`; `probe_rows`: rows meeting the write's other
    conditions (its target's WHERE values come from row `probe_index` of them)."""
    wd = cand["write"]
    slots = wd.get("slots") or {}
    unique = {c.lower() for c in wd.get("unique") or []} | {c.lower() for c in wd.get("conflict") or []}
    target = W.bare(wd.get("target") or "")
    values, how = {}, {}
    k = 0
    for pname, typ in types.items():
        s = slots.get(pname) or {"role": "other"}
        role, col, table = s.get("role"), (s.get("column") or "").lower(), W.bare(s.get("table") or "")
        if role == "limit":
            values[pname], how[pname] = int(cfg["limit_value"]), "limit"
            continue
        if pinned and col in pinned and role in ("where", "insert", "set") and not s.get("array"):
            values[pname], how[pname] = pinned[col], f"the large tenant's {col}"
            continue
        if role == "where" and col:
            src = probe_rows if (table == target and probe_rows) else rows_of(table)
            if s.get("array") or (typ or "").endswith("[]"):
                vals = [_get(r, col) for r in (src or [])[:int(cfg["array_items"])] if _get(r, col) is not None]
                values[pname], how[pname] = vals, f"{len(vals)} values of {table}.{col} from the sandbox's rows"
                continue
            row = (src or [])[min(probe_index, len(src) - 1)] if src else None
            if row is not None and _has(row, col):
                values[pname], how[pname] = _get(row, col), f"{table}.{col} of a row the write's other conditions select"
                continue
        if role in ("insert", "set") and col:
            src = rows_of(table or target)
            row = src[len(src) // 2] if src else None
            base = _get(row, col) if row is not None else None
            if col in unique:
                k += 1
                values[pname], how[pname] = _fresh(base, typ, fresh_base.get(pname, 0) + k), f"a new value for {table or target}.{col} (one per row)"
                continue
            if row is not None and _has(row, col):
                values[pname], how[pname] = base, f"copied from a row of {table or target}"
                continue
        values[pname], how[pname] = _default(typ, clock), f"a value of type {typ}"
    return values, how


def _pinned_rows(rows: list[dict] | None, pinned: dict | None) -> list[dict] | None:
    """The probe's rows that hold the pinned values (None when there are none: the values then come from rows_of)."""
    if not pinned or rows is None:
        return rows
    keep = [r for r in rows if all(str(_get(r, c)) == str(v) for c, v in pinned.items() if _has(r, c))]
    return keep or None


def _pin_where(sb, table: str, pinned: dict | None, as_text) -> str:
    """`col = value` for the pinned columns this table has ('' when none)."""
    if not pinned:
        return ""
    try:
        cols = {c.lower(): c for c in sb.column_types(table)}
    except Exception:       # noqa: BLE001 -- the table's columns unknown: nothing pinned
        return ""
    parts = [f"{as_text(cols[c])} = '{str(v).replace(chr(39), chr(39) * 2)}'" for c, v in pinned.items() if c in cols]
    return " AND ".join(parts)


def _has(row: dict, col: str) -> bool:
    return any(k.lower() == col for k in row)


def _get(row: dict | None, col: str):
    if not row:
        return None
    for k, v in row.items():
        if k.lower() == col:
            return v
    return None


# ---------------------------------------------------------------------------- PostgreSQL

def pg_literal(value, typ: str) -> str:
    t = (typ or "text").strip()
    if value is None:
        return f"CAST(NULL AS {t})"
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, (dict,)) or (isinstance(value, list) and t in ("json", "jsonb")):
        text = json.dumps(value)
    elif isinstance(value, list):
        if t in ("json", "jsonb"):
            text = json.dumps(value)
        else:
            def item(x):
                if x is None:
                    return "NULL"
                if isinstance(x, (dict, list)):
                    x = json.dumps(x)
                return '"' + str(x).replace("\\", "\\\\").replace('"', '\\"') + '"'
            text = "{" + ",".join(item(x) for x in value) + "}"
    else:
        text = str(value)
    return f"CAST('{text.replace(chr(39), chr(39) * 2)}' AS {t})"


def render(sql: str, values: dict, types: dict, literal=pg_literal) -> str:
    def one(m: re.Match) -> str:
        name = "p" + m.group(1)
        if name not in values:
            return m.group(0)
        return literal(values[name], types.get(name) or "")
    return re.sub(r"\$(\d+)\b", one, sql)


def _modify_nodes(node: dict, out: list[dict]) -> None:
    if node.get("Node Type") == "ModifyTable":
        out.append(node)
    for c in node.get("Plans") or []:
        _modify_nodes(c, out)


class PgWrites:
    def __init__(self, sb, cand: dict, cfg: dict, log):
        self.sb, self.cand, self.cfg, self.log = sb, cand, cfg, log
        self.sql = cand["baseline_sql"].strip().rstrip(";")
        self.stage = "prepare"
        self.cache = getattr(sb, "_codecop_write_cache", None)
        if self.cache is None:
            self.cache = sb._codecop_write_cache = {"rows": {}, "cols": {}}
        self.values: dict = {}
        self.types: dict = {}
        self.how: dict = {}
        self.tried = 0
        self.prelude = ""       # statements run first inside every measuring transaction (rolled back with it)

    # what the server says the parameters are
    def param_types(self) -> dict[str, str]:
        n = sorted({int(x) for x in re.findall(r"\$(\d+)\b", self.sql)})
        if not n:
            return {}
        for _ in range(len(n) + 1):
            try:
                text = self.sb._psql(self.sb.SESSION + f"PREPARE codecop_w AS {self.sb.frozen(self.sql)};\n"
                                     "SELECT array_to_json(parameter_types::text[]) FROM pg_prepared_statements WHERE name = 'codecop_w';\n").strip()
                break
            except QueryError as e:
                # a parameter the server cannot type from where it stands (`$3 IS NULL OR ...`): typed from its column, else text
                m = re.search(r"could not determine data type of parameter \$(\d+)", str(e))
                if not m:
                    raise
                k = m.group(1)
                col = ((self.cand["write"].get("slots") or {}).get(f"p{k}") or {})
                typ = self._column_type(col) or "text"
                self.sql = re.sub(rf"\${k}\b(?!\s*::)", f"${k}::{typ}", self.sql)
        else:
            raise QueryError("parameter types could not be determined")
        got = json.loads(text.splitlines()[-1]) if text else []
        return {f"p{i + 1}": t for i, t in enumerate(got) if i + 1 in n}

    def _column_type(self, slot: dict) -> str:
        if not slot.get("table") or not slot.get("column"):
            return ""
        try:
            types = self.sb.column_types(slot["table"])
        except QueryError:
            return ""
        return next((t for c, t in types.items() if c.lower() == slot["column"].lower()), "")

    def rows_of(self, table: str) -> list[dict]:
        key = W.bare(table)
        if key in self.cache["rows"]:
            return self.cache["rows"][key]
        name = next((t for t in self.cand.get("tables") or [] if W.bare(t) == key), table)
        try:
            q = self.sb._q(name) if hasattr(self.sb, "_q") else name
            pin = _pin_where(self.sb, name, getattr(self, "pinned", None), lambda c: f'"{c}"::text')
            got = self.sb.rows(f"SELECT * FROM {q} WHERE {pin} LIMIT 40") if pin else \
                self.sb.rows(f"SELECT * FROM {q} OFFSET (SELECT count(*) / 3 FROM {q}) LIMIT 40")
            if not got and not pin:
                got = self.sb.rows(f"SELECT * FROM {q} LIMIT 40")
        except QueryError:
            got = []
        self.cache["rows"][key] = got
        return got

    def volatile(self, table: str) -> list[str]:
        key = W.bare(table)
        if key in self.cache["cols"]:
            return self.cache["cols"][key]
        try:
            self.sb.column_types(table)
            meta = (getattr(self.sb, "_meta", {}) or {}).get(self.sb._name(table)) or {}
        except QueryError:
            meta = {}
        out = sorted(n for n, c in meta.items() if c.get("identity") or c.get("generated") or PG_VOLATILE_DEFAULT.search(str(c.get("default") or "")))
        self.cache["cols"][key] = out
        return out

    def explain(self, sql: str, n: int) -> list[dict]:
        script = self.sb.SESSION + "".join(
            f"BEGIN;\n{self.prelude}\\echo {MARK}\nEXPLAIN (ANALYZE, BUFFERS, WAL, TIMING OFF, FORMAT JSON) {sql};\nROLLBACK;\n" for _ in range(n))
        chunks = [c.strip() for c in self.sb._psql(script).split(MARK)[1:]]
        return [json.loads(c)[0] for c in chunks if c]

    def read(self, plans: list[dict]) -> dict:
        from .engines.postgres import walk_plan, plan_text
        timed = plans[1:] or plans
        best = min(timed, key=lambda p: float(p.get("Execution Time") or 0))
        root = best["Plan"]
        scans: list[dict] = []
        walk_plan(root, scans, {})
        mods: list[dict] = []
        _modify_nodes(root, mods)
        affected = 0
        for mnode in mods:
            ch = (mnode.get("Plans") or [{}])[0]
            affected += int(round(float(ch.get("Actual Rows") or 0) * float(ch.get("Actual Loops") or 1)))
            if mnode.get("Tuples Inserted") is not None:
                affected = max(affected, int(mnode.get("Tuples Inserted") or 0) + int(mnode.get("Conflicting Tuples") or 0))
        bs = getattr(self.sb, "block_size", 8192)
        hit, readb = int(root.get("Shared Hit Blocks") or 0), int(root.get("Shared Read Blocks") or 0)
        trig = best.get("Triggers") or []
        return {"ok": True, "error": "", "read_rows": sum(s["rows"] for s in scans), "read_bytes": (hit + readb) * bs,
                "result_rows": int(round(float(root.get("Actual Rows") or 0))), "duration_ms": float(best.get("Execution Time") or 0),
                "runs": [float(p.get("Execution Time") or 0) for p in timed], "explain": plan_text(root), "scans": scans,
                "node_types": sorted({s["node"] for s in scans}), "shared_hit_blocks": hit, "shared_read_blocks": readb,
                "rows_removed": sum(s["removed"] for s in scans),
                "write": {"kind": self.cand["write"]["kind"], "affected_rows": affected, "wal_bytes": int(root.get("WAL Bytes") or 0),
                          "wal_records": int(root.get("WAL Records") or 0), "wal_fpi": int(root.get("WAL FPI") or 0),
                          "dirtied_blocks": int(root.get("Shared Dirtied Blocks") or 0), "written_blocks": int(root.get("Shared Written Blocks") or 0),
                          "trigger_ms": round(sum(float(t.get("Time") or 0) for t in trig), 3),
                          "relations": sorted({m.get("Relation Name") for m in mods if m.get("Relation Name")}),
                          "operations": sorted({m.get("Operation") for m in mods if m.get("Operation")})}}

    def digest(self, sql: str) -> tuple[str | None, str]:
        """(hash of the final state of every written table and of the RETURNING output, how it was compared)."""
        wd = self.cand["write"]
        tables = [t for t in self.cand.get("tables") or [] if W.bare(t) == W.bare(wd.get("target") or "")] or [wd.get("target")]
        parts = []
        ret = ""
        if wd.get("returning") and not re.match(r"^\s*WITH\b", sql, re.I):
            vol = sorted({c for t in tables for c in self.volatile(t)})
            arr = "ARRAY[" + ",".join("'" + c.replace("'", "''") + "'" for c in vol) + "]::text[]" if vol else "ARRAY[]::text[]"
            ret = (f"\\echo {MARK}\nWITH codecop_w AS ({sql}) SELECT count(*) || ':' || coalesce(sum(hashtextextended((to_jsonb(codecop_w) - {arr})::text, 0)), 0) "
                   "FROM codecop_w;\n")
        else:
            ret = f"\\echo {MARK}\n\\o /dev/null\n{sql};\n\\o\n\\echo -\n"
        for t in tables:
            vol = self.volatile(t)
            arr = "ARRAY[" + ",".join("'" + c.replace("'", "''") + "'" for c in vol) + "]::text[]" if vol else "ARRAY[]::text[]"
            q = self.sb._q(t)
            parts.append(f"\\echo {MARK}\nSELECT count(*) || ':' || coalesce(sum(hashtextextended((to_jsonb(r) - {arr})::text, 0)), 0) FROM {q} r;\n")
        script = self.sb.SESSION + "BEGIN;\n" + self.prelude + ret + "".join(parts) + "ROLLBACK;\n"
        out = [c.strip() for c in self.sb._psql(script).split(MARK)[1:]]
        how = ("final rows of " + ", ".join(W.bare(t) for t in tables) + (" and the RETURNING output" if wd.get("returning") and ret.startswith(f"\\echo {MARK}\nWITH") else "")
               + " (columns a sequence, clock or random default fills left out)")
        return hashlib.sha1("|".join(out).encode()).hexdigest()[:16], how

    def baseline(self, runs: int) -> dict:
        self.stage = "prepare"
        self.types = self.param_types()
        clock = getattr(self.sb, "clock", "") or ""
        wd = self.cand["write"]
        probe: list[dict] | None = None
        has_where = any((wd.get("slots") or {}).get(p, {}).get("role") == "where" for p in self.types)
        if wd.get("probe_sql") and has_where:
            self.stage = "values"
            other = {p: _default(t, clock) for p, t in self.types.items() if (wd.get("slots") or {}).get(p, {}).get("role") != "where"}
            try:
                probe = self.sb.rows(self.sb.frozen(render(wd["probe_sql"], other, self.types)) + f" LIMIT {int(self.cfg['probe_rows'])}")
            except QueryError:
                probe = None
        fresh = {}
        if any((wd.get("slots") or {}).get(p, {}).get("column", "").lower() in {c.lower() for c in wd.get("unique") or []} for p in self.types):
            fresh = {p: 0 for p in self.types}
        tries = max(1, min(int(self.cfg["probe_rows"]), len(probe) if probe else (int(self.cfg["probe_rows"]) if has_where else 1)))
        chosen = None
        self.stage = "baseline"
        for i in range(tries):
            values, how = choose_values(self.cand, self.types, self.rows_of, fresh, clock, self.cfg, _pinned_rows(probe, getattr(self, "pinned", None)), i,
                                         getattr(self, "pinned", None))
            text = self.sb.frozen(render(self.sql, values, self.types))
            try:
                got = self.read(self.explain(text, 1))
            except QueryError as e:
                if self.prelude or "no unique or exclusion constraint matching the ON CONFLICT" not in str(e) or not wd.get("conflict"):
                    raise
                # the sandbox built the table's unique key as a plain index (its generated rows repeat values): inside the
                # rolled-back transaction, one row per conflict key is kept and the key made unique, as production has it
                t = self.sb._q(wd["target"])
                # (a key that is an expression, `sha256(url::bytea)`, goes in as it is, in parentheses)
                cols = ", ".join(('"' + c.replace('"', '""') + '"') if re.fullmatch(r"\w+", c) else f"({c})" for c in wd["conflict"])
                # one pass with a window (a self-join on IS NOT DISTINCT FROM is a nested loop: minutes on 200,000 rows)
                self.prelude = (f"DELETE FROM {t} WHERE ctid IN (SELECT ctid FROM (SELECT ctid, row_number() OVER (PARTITION BY {cols}) "
                                f"AS codecop_rn FROM {t}) codecop_d WHERE codecop_rn > 1);\n"
                                f"CREATE UNIQUE INDEX codecop_w_conflict ON {t} ({cols});\n")
                got = self.read(self.explain(text, 1))
            self.tried = i + 1
            chosen = (values, how, text, got)
            if got["write"]["affected_rows"] > 0 or not has_where or probe == []:
                break
        values, how, text, got = chosen
        if got["write"]["affected_rows"] == 0 and has_where and wd.get("row_conditions"):
            # no generated row meets the write's other conditions (`completed_at IS NULL` on data where it never is): the
            # row its values come from is given them, inside the rolled-back transaction, as a rule fixture would
            slots = wd.get("slots") or {}
            ident = [(s["column"], pg_literal(values[p], self.types.get(p) or "")) for p, s in slots.items()
                     if p in values and s.get("role") == "where" and s.get("op") == "eq" and not s.get("array")
                     and W.bare(s.get("table") or "") == W.bare(wd.get("target") or "")]
            if ident:
                t = self.sb._q(wd["target"])
                sets = ", ".join(f'"{c["column"]}" = {c["value"]}' for c in wd["row_conditions"])
                where = " AND ".join(f'"{c}" = {v}' for c, v in ident)
                pre = self.prelude + f"UPDATE {t} SET {sets} WHERE ctid = (SELECT ctid FROM {t} WHERE {where} LIMIT 1);\n"
                old, self.prelude = self.prelude, pre
                try:
                    got2 = self.read(self.explain(text, 1))
                except QueryError:
                    got2 = None
                if got2 is not None and got2["write"]["affected_rows"] > 0:
                    how = {**how, "_row": "the row was given the write's other conditions (" + ", ".join(
                        f"{c['column']} = {c['value']}" for c in wd["row_conditions"]) + ") inside the rolled-back transaction"}
                else:
                    self.prelude = old
        self.values, self.how, self.text = values, how, text
        m = self.read(self.explain(text, runs + 1))
        # the final state is hashed only when a variant is compared with it: the hash reads the whole target table
        # (every row as JSON), the largest part of a write baseline on a wide table, and nothing else uses it
        h, compared = self.digest(text) if self.cand.get("variants") else (None, "not compared: no variant")
        self.base_hash = h
        m["result_hash"] = h or ""
        m["write"].update(params_used={k: _short(v) for k, v in values.items()}, params_how=how, tried=self.tried,
                          predicate_params=has_where, state_hash=h, state_compared=compared, sql_run=for_display(text, 4000))
        return m

    def variant(self, v: dict, runs: int) -> tuple[dict, bool | None, str]:
        sb = self.sb
        try:
            sb.apply_setup(v.get("setup_sql") or [])
            text = sb.frozen(render(v.get("sql") or self.sql, self.values, self.types))
            m = self.read(self.explain(text, runs + 1))
            h, compared = self.digest(text)
        finally:
            sb.undo_setup(v.get("setup_sql") or [])
        m["result_hash"] = h or ""
        if h and self.base_hash and h != self.base_hash:
            # the baseline's own state again: when it is not what it was, the state is not repeatable and nothing is compared
            again, _ = self.digest(self.text)
            if again != self.base_hash:
                return m, None, "not compared: the baseline's final state differs between two runs (a value the database fills per run)"
        return m, (None if not h or not self.base_hash else h == self.base_hash), compared


def _short(v):
    if isinstance(v, str) and len(v) > 120:
        return v[:117] + "..."
    if isinstance(v, (dict, list)):
        t = json.dumps(v, default=str)
        return t if len(t) <= 120 else t[:117] + "..."
    return v


# ---------------------------------------------------------------------------- SQLite

def sqlite_literal(value, typ: str = "") -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (dict, list)):
        value = json.dumps(value)
    return "'" + str(value).replace("'", "''") + "'"


class SqliteWrites:
    """SQLite: the write runs on a writable measuring connection inside BEGIN ... ROLLBACK."""

    def __init__(self, sb, cand: dict, cfg: dict, log):
        self.sb, self.cand, self.cfg, self.log = sb, cand, cfg, log
        self.sql = cand["baseline_sql"].strip().rstrip(";")
        self.stage = "prepare"
        self.meter = getattr(sb, "_codecop_write_meter", None)
        self.values, self.types, self.how = {}, {}, {}

    def _meter(self):
        if self.meter is None:
            from .engines import sqlite as S
            m = S.Meter.__new__(S.Meter)
            m.lib, m.version = S._library()
            import ctypes
            m.db = ctypes.c_void_p()
            path = getattr(self.sb, "path", None) or getattr(self.sb, "db_path", None)
            rc = m.lib.sqlite3_open_v2(str(path).encode(), ctypes.byref(m.db), 2, None)      # SQLITE_OPEN_READWRITE
            if rc != 0:
                raise SandboxError(f"SQLite sandbox: could not open a writable measuring connection (code {rc})")
            m._timer = None
            self.meter = self.sb._codecop_write_meter = m
        return self.meter

    def rows_of(self, table: str) -> list[dict]:
        try:
            return self.sb.rows(f'SELECT * FROM "{W.bare(table)}" LIMIT 40 OFFSET (SELECT count(*) / 3 FROM "{W.bare(table)}")')
        except QueryError:
            return []

    def _types(self) -> dict[str, str]:
        out = {}
        for n in sorted({int(x) for x in re.findall(r"\$(\d+)\b", self.sql)}):
            s = (self.cand["write"].get("slots") or {}).get(f"p{n}") or {}
            typ = ""
            if s.get("column") and s.get("table"):
                try:
                    info = self.sb.rows(f"SELECT type FROM pragma_table_info('{W.bare(s['table'])}') WHERE lower(name) = lower('{s['column']}')")
                    typ = (info[0]["type"] if info else "") or ""
                except QueryError:
                    typ = ""
            out[f"p{n}"] = typ.lower() or "text"
        return out

    def run_once(self, text: str, state: bool) -> dict:
        m = self._meter()
        t = float(getattr(self.sb, "statement_timeout_s", 60))
        m.run("BEGIN", t)
        try:
            before = self._changes(m)
            prefix = getattr(self, "prefix", "")
            prep = m.run(prefix, t) if prefix else None
            got = m.run(text, t)
            affected = self._changes(m) - before
            h = self._state(m) if state else None
        finally:
            m.run("ROLLBACK", t)
        page = getattr(self.sb, "page_size", 4096)
        parts = [prep, got] if prep else [got]
        pages = sum(p.pages for p in parts)
        return {"ok": True, "error": "", "read_rows": sum(p.full_scan_rows for p in parts), "read_bytes": pages * page,
                "result_rows": got.rows, "duration_ms": round(sum(p.ms for p in parts), 3), "pages": pages,
                "vm_steps": sum(p.vm_steps for p in parts),
                "write": {"kind": self.cand["write"]["kind"], "affected_rows": max(affected, 0)}, "result_hash": h or ""}

    def _changes(self, m) -> int:
        fn = getattr(m.lib, "sqlite3_total_changes", None)
        return int(fn(m.db)) if fn else 0

    def _state(self, m) -> str:
        t = W.bare(self.cand["write"].get("target") or "")
        import ctypes
        lib = m.lib
        stmt = ctypes.c_void_p()
        sql = f'SELECT count(*), total(length(quote("{t}".rowid)) ) FROM "{t}"'
        cols_sql = f"SELECT group_concat('quote(\"' || name || '\")', '||'',''||') FROM pragma_table_info('{t}')"
        try:
            expr = self.sb.rows(cols_sql)
            expr = list(expr[0].values())[0] if expr else None
        except QueryError:
            expr = None
        sql = f'SELECT {expr} FROM "{t}" ORDER BY 1' if expr else f'SELECT count(*) FROM "{t}"'
        raw = sql.encode()
        if lib.sqlite3_prepare_v2(m.db, raw, len(raw), ctypes.byref(stmt), None) != 0:
            return ""
        h = hashlib.sha1()
        lib.sqlite3_column_text.restype = ctypes.c_char_p
        try:
            while lib.sqlite3_step(stmt) == 100:
                h.update(lib.sqlite3_column_text(stmt, 0) or b"")
                h.update(b"\n")
        finally:
            lib.sqlite3_finalize(stmt)
        return h.hexdigest()[:16]

    def _reference_values(self, wd: dict, values: dict) -> dict:
        """A fresh unique key can include an existing parent key. Pick the parent tuple together."""
        from .datagen_sqlite import ident
        from .relations import DECLARED

        target = W.bare(wd.get("target"))
        slots = {p: W.bare(s.get("column")) for p, s in (wd.get("slots") or {}).items()
                 if p in self.types and s.get("role") in ("insert", "set")}
        unique = {W.bare(c) for key in ("unique", "conflict") for c in wd.get(key) or []}
        needed = set(slots.values()) & unique
        bound = dict(getattr(self, "pinned", None) or {})
        refs = {}
        for link in getattr(self.sb, "_write_links", {}).get(target, ()):
            if link.get("source") != DECLARED and not link.get("enforced"):
                continue
            pairs = {W.bare(x["column"]): x["parent_column"] for x in [link, *(link.get("same_as_parent") or [])]}
            if not needed.intersection(pairs):
                continue
            if not link.get("enforced") or not set(pairs).issubset(slots.values()):
                raise QueryError(f"Cannot verify the complete key from {target} to {link['parent']}")
            fields, where = [], []
            for col, parent in pairs.items():
                field = f"p.{ident(parent)}"
                fields.append(f"{field} AS {ident(col)}")
                where.append(f"{field} = {sqlite_literal(bound[col])}" if col in bound else f"{field} IS NOT NULL")
            # SQLite counts matched rows even when an UPDATE writes the
            # original key back. For moves choose a different parent tuple.
            if wd.get("kind") == "update":
                old = {W.bare(s["column"]): values[p] for p, s in wd["slots"].items()
                       if p in values and s.get("role") == "where" and s.get("op") == "eq"
                       and W.bare(s.get("table") or "") == target}
                if set(pairs) <= old.keys():
                    same = [f"p.{ident(pk)} IS {sqlite_literal(old[col])}" for col, pk in pairs.items()]
                    where.append("NOT (" + " AND ".join(same) + ")")
            rows = self.sb.rows(f"SELECT {', '.join(fields)} FROM {self.sb._q(link['parent'])} p "
                                f"WHERE {' AND '.join(where)} LIMIT 1")
            if not rows:
                raise QueryError(f"No matching parent key from {target} to {link['parent']}")
            bound.update(rows[0])
            for pname, col in slots.items():
                if col in pairs:
                    refs[pname] = (bound[col], f"existing key from {link['parent']}.{pairs[col]}")
        return refs

    def _retry_delete(self, wd: dict, values: dict) -> tuple[dict, dict] | None:
        """An empty retention delete may have sampled a group smaller than the synthetic limit."""
        if wd["kind"] != "delete" or getattr(self, "pinned", None) or self.prefix or self.cand.get("params"):
            return None
        slots = wd.get("slots") or {}
        limits = [p for p, slot in slots.items() if slot["role"] == "limit"]
        keys = [p for p, slot in slots.items() if slot["role"] == "where" and slot.get("op") == "eq"
                and W.bare(slot.get("table") or "") == W.bare(wd["target"])]
        if len(limits) != 1 or len(keys) != 1 or set(values) != set(keys + limits):
            return None
        key, limit = keys[0], limits[0]
        if values[limit] < 1:
            return None
        table, col = self.sb._q(wd["target"]), self.sb._q(slots[key]["column"])
        try:
            rows = self.sb.rows(f"SELECT {col} AS k, count(*) AS n FROM {table} WHERE {col} IS NOT NULL "
                                f"GROUP BY {col} HAVING count(*) > {int(values[limit])} ORDER BY count(*) DESC, {col} LIMIT 1")
        except QueryError:
            return None
        if not rows:
            return None
        n = int(rows[0]["n"])
        return ({key: rows[0]["k"], limit: values[limit]},
                {key: f"largest generated group ({n} rows) after empty probes", limit: "limit"})

    def baseline(self, runs: int) -> dict:
        self.types = self._types()
        wd = self.cand["write"]
        has_where = any((wd.get("slots") or {}).get(p, {}).get("role") == "where" for p in self.types)
        probe = None
        if wd.get("probe_sql") and has_where:
            other = {p: _default(t, "") for p, t in self.types.items() if (wd.get("slots") or {}).get(p, {}).get("role") != "where"}
            try:
                sql = wd["probe_sql"]
                # SELECT * omits SQLite's implicit row identifiers.
                ids = {s["column"].lower() for s in wd["slots"].values() if s["role"] == "where"
                       and s.get("column", "").lower() in {"rowid", "oid", "_rowid_"}}
                if ids and sql.startswith("SELECT * FROM "):
                    sql = sql.replace("SELECT *", "SELECT " + ", ".join(sorted(ids)) + ", *", 1)
                probe = self.sb.rows(render(sql, other, self.types, sqlite_literal) + f" LIMIT {int(self.cfg['probe_rows'])}")
            except QueryError:
                probe = None
        self.stage = "baseline"
        tries = max(1, min(int(self.cfg["probe_rows"]), len(probe) if probe else (int(self.cfg["probe_rows"]) if has_where else 1)))
        for i in range(tries):
            values, how = choose_values(self.cand, self.types, self.rows_of, {p: 0 for p in self.types}, "", self.cfg,
                                         _pinned_rows(probe, getattr(self, "pinned", None)), i, getattr(self, "pinned", None))
            for pname, (value, source) in self._reference_values(wd, values).items():
                values[pname], how[pname] = value, source
            text = self.sb.frozen(render(self.sql, values, self.types, sqlite_literal))
            prefix = wd.get("insert_before_update", "")
            if prefix:
                from .library_sql import _prefix
                # Only the checked INSERT of the same key may run beside the UPDATE.
                expected = _prefix(re.sub(r"\$\d+", "?", prefix), re.sub(r"\$\d+", "?", self.sql))
                if expected != prefix:
                    raise QueryError("Library upsert does not match the measured update key")
            self.prefix = render(prefix, values, self.types, sqlite_literal)
            got = self.run_once(text, False)
            if got["write"]["affected_rows"] > 0 or not has_where:
                break
        else:
            retry = self._retry_delete(wd, values)
            if retry:
                trial = self.sb.frozen(render(self.sql, retry[0], self.types, sqlite_literal))
                i += 1
                if self.run_once(trial, False)["write"]["affected_rows"] > 0:
                    values, how = retry
                    text = trial
        self.values, self.how, self.text = values, how, text
        timed = [self.run_once(text, False) for _ in range(max(runs, 1))]
        m = timed[-1]
        m["runs"] = [t["duration_ms"] for t in timed]
        m["duration_ms"] = min(m["runs"])
        # the final state only when a variant is compared with it (it reads the whole target table)
        m["result_hash"] = self.run_once(text, True)["result_hash"] if self.cand.get("variants") else ""
        m["write"].update(params_used={k: _short(v) for k, v in values.items()}, params_how=how, tried=i + 1, predicate_params=has_where,
                          state_hash=m["result_hash"], state_compared=f"final rows of {W.bare(wd.get('target') or '')}", sql_run=for_display(self.prefix + "; " + text if self.prefix else text, 4000))
        return m

    def variant(self, v: dict, runs: int) -> tuple[dict, bool | None, str]:
        try:
            self.sb.apply_setup(v.get("setup_sql") or [])
            text = self.sb.frozen(render(v.get("sql") or self.sql, self.values, self.types, sqlite_literal))
            timed = [self.run_once(text, False) for _ in range(max(runs, 1))]
            h = self.run_once(text, True)["result_hash"]
        finally:
            self.sb.undo_setup(v.get("setup_sql") or [])
        m = timed[-1]
        m["runs"] = [t["duration_ms"] for t in timed]
        m["result_hash"] = h
        base = self.run_once(self.text, True)["result_hash"]
        return m, (h == base if h and base else None), f"final rows of {W.bare(self.cand['write'].get('target') or '')}"


# ---------------------------------------------------------------------------- ClickHouse

def ch_literal(value, typ: str = "") -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(ch_literal(x) for x in value) + "]"
    if isinstance(value, dict):
        value = json.dumps(value)
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


class ChWrites:
    """ClickHouse: no transactions. An INSERT runs into an empty copy of its table; a mutation on a full copy."""

    def __init__(self, sb, cand: dict, cfg: dict, log):
        self.sb, self.cand, self.cfg, self.log = sb, cand, cfg, log
        self.sql = cand["baseline_sql"].strip().rstrip(";")
        self.stage = "prepare"
        self.values, self.types, self.how = {}, {}, {}

    def rows_of(self, table: str) -> list[dict]:
        try:
            pin = _pin_where(self.sb, table, getattr(self, "pinned", None), lambda c: f"toString(`{c}`)")
            return self.sb.rows(f"SELECT * FROM {table}" + (f" WHERE {pin}" if pin else "") + " LIMIT 40")
        except QueryError:
            return []

    def _types(self) -> dict[str, str]:
        out = {}
        wd = self.cand["write"]
        cols = {}
        try:
            for r in self.sb.rows(f"SELECT name, type FROM system.columns WHERE table = '{W.bare(wd['target'])}'"):
                cols[r["name"].lower()] = r["type"]
        except QueryError:
            pass
        for n in sorted({int(x) for x in re.findall(r"\$(\d+)\b", self.sql)}):
            s = (wd.get("slots") or {}).get(f"p{n}") or {}
            out[f"p{n}"] = cols.get((s.get("column") or "").lower()) or "String"
        return out

    def _copy(self, full: bool) -> str:
        t = self.cand["write"]["target"]
        name = f"codecop_w_{W.bare(t)}_{uuid.uuid4().hex[:6]}"
        db = t.split(".")[0] + "." if "." in t else ""
        self.sb.execute(f"CREATE TABLE {db}{name} AS {t}")
        if full:
            self.sb.execute(f"INSERT INTO {db}{name} SELECT * FROM {t}")
        return db + name

    def _run(self, text: str, runs: int) -> dict:
        t = self.cand["write"]["target"]
        tag = uuid.uuid4().hex[:12]
        kind = self.cand["write"]["kind"]
        logged = []
        affected = 0
        for i in range(max(runs, 1)):
            copy = self._copy(full=kind == "ch_mutation")
            try:
                body = re.sub(rf"(?<![\w.`\"]){re.escape(t)}(?![\w`\"])", copy, text, count=1)
                settings = {"query_id": f"codecopw-{tag}-{i}", "log_queries": 1, "mutations_sync": 2,
                            "max_partitions_per_insert_block": 0}
                self.sb._http(body, None, settings)
                rows = self.sb.rows(f"SELECT count() AS n FROM {copy}")
                affected = int(rows[0]["n"]) if rows and kind != "ch_mutation" else affected
            finally:
                self.sb.execute(f"DROP TABLE IF EXISTS {copy} SYNC")
        self.sb._http("SYSTEM FLUSH LOGS")
        logged = self.sb.rows("SELECT query_id, read_rows, read_bytes, written_rows, written_bytes, query_duration_ms, memory_usage "
                              "FROM system.query_log WHERE type = 'QueryFinish' AND query_id LIKE {p:String} ORDER BY query_id",
                              {"p": f"codecopw-{tag}-%"})
        if not logged:
            return {"ok": False, "error": "the write did not appear in system.query_log", "write": {"kind": kind}}
        best = min(logged, key=lambda r: int(r["query_duration_ms"]))
        return {"ok": True, "error": "", "read_rows": int(best["read_rows"]), "read_bytes": int(best["read_bytes"]), "result_rows": 0,
                "duration_ms": float(best["query_duration_ms"]), "runs": [float(r["query_duration_ms"]) for r in logged],
                "memory_bytes": max(int(r["memory_usage"]) for r in logged),
                "write": {"kind": kind, "affected_rows": int(best.get("written_rows") or 0) or affected,
                          "written_rows": int(best.get("written_rows") or 0), "written_bytes": int(best.get("written_bytes") or 0),
                          "copy": "full copy" if kind == "ch_mutation" else "empty copy"}}

    def baseline(self, runs: int) -> dict:
        self.types = self._types()
        values, how = choose_values(self.cand, self.types, self.rows_of, {p: 0 for p in self.types}, "", self.cfg, None, 0,
                                     getattr(self, "pinned", None))
        self.values, self.how = values, how
        self.stage = "baseline"
        text = render(self.sql, values, self.types, ch_literal)
        if self.cand["write"].get("kind") == "insert_batch":
            # the driver sends the rows: one block of the table's own rows stands for them (`[writes] limit_value` rows)
            t = self.cand["write"]["target"]
            cols = re.search(r"\(([^()]*)\)\s*$", self.sql.strip())
            pick = cols.group(1) if cols else "*"
            text = f"INSERT INTO {t}{' (' + pick + ')' if cols else ''} SELECT {pick} FROM {t} LIMIT {int(self.cfg['limit_value'])}"
            self.how["_rows"] = f"a block of {int(self.cfg['limit_value'])} of the table's own rows stands for the rows the client sends"
        if re.search(r"\{\w+\s*:\s*[^{}]+\}", text):
            def fill(m):
                typ = m.group(2)
                return ch_literal(_default(typ, ""))
            text = re.sub(r"\{(\w+)\s*:\s*([^{}]+)\}", fill, text)
        self.text = self.sb.frozen(text) if hasattr(self.sb, "frozen") else text
        m = self._run(self.text, runs)
        if m.get("ok"):
            m["write"].update(params_used={k: _short(v) for k, v in values.items()}, params_how=how, predicate_params=False,
                              state_compared="rows written to the copy", sql_run=for_display(self.text, 4000))
        return m

    def variant(self, v: dict, runs: int) -> tuple[dict, bool | None, str]:
        m = self._run(render(v.get("sql") or self.sql, self.values, self.types, ch_literal), runs)
        return m, None, "not compared: ClickHouse write variants are measured on copies"


def stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
