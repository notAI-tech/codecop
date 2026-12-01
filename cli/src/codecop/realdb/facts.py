"""What the pulled db files say, in the form rank, profile, report and coverage use.

Reads db_catalog.json, db_match.json and db_sample.json from an out dir. Nothing here
connects to anything. Every fact carries where it came from (`real catalog`, `real workload`,
`real sample`), so a number that was measured is never confused with one that was inferred.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from . import CATALOG_FILE, MATCH_FILE, SAMPLE_FILE, WORKLOAD_FILE
from .. import sizes
from .match import SPREAD_KEYS

REAL_CATALOG = "real catalog"
REAL_WORKLOAD = "real workload"
REAL_SAMPLE = "real sample"
INFERRED = "inferred"
TIER_SCHEMA_AND_WORKLOAD = "real schema + real workload, synthetic data"
TIER_SCHEMA = "real schema, synthetic data"
# A measured query below this share of all bytes read is known to be cheap: it ranks below queries nothing is known about.
NEGLIGIBLE_SHARE = 0.0001
LOADABLE = re.compile(r"MergeTree$")
TTL_CLAUSE = re.compile(r"\sTTL\s.+?(?=\sSETTINGS\s|\Z)", re.I | re.S)
SETTINGS_CLAUSE = re.compile(r"\sSETTINGS\s+(.+)\Z", re.I | re.S)
KEEP_SETTINGS = ("index_granularity", "allow_nullable_key")


def _read(out_dir: Path, name: str) -> dict | None:
    path = out_dir / name
    try:
        return json.loads(path.read_text()) if path.exists() else None
    except ValueError:
        return None


USER_MARK = "<user>"


def masked_word(catalog: dict | None) -> str:
    """The word an earlier pull masked as `<user>` inside definitions and query texts, when the files prove what it was.

    Pulls before the fix scrubbed the account name out of statement text too. When the account name is an ordinary SQL
    word, that replaced the word everywhere. The catalog keeps each column's default kind separately (never scrubbed),
    so a column whose kind is DEFAULT and whose definition reads `<type> <user> <expression>` proves the word was
    `default`. Returns "" when nothing was masked or nothing proves it."""
    for conn in ((catalog or {}).get("connections") or {}).values():
        for t in conn.get("tables") or []:
            sql = t.get("create_sql") or ""
            if USER_MARK not in sql:
                continue
            for c in t.get("columns") or []:
                if c.get("default_kind") == "DEFAULT" and re.search(rf"`{re.escape(c['name'])}`\s+[^,]*?\s{re.escape(USER_MARK)}\s", sql):
                    return "default"
    return ""


def masked_word_in_workload(workload: dict | None, catalog: dict | None) -> str:
    """The same question for a workload file whose catalog was pulled again later and no longer holds the proof.

    Two things in the texts prove the word was `default`: a function name that only exists with it (`...Or<user>(`,
    as in dictGetOrDefault), or the marker used as a database prefix of a table the catalog lists in the database
    `default`."""
    in_default = {t["name"] for conn in ((catalog or {}).get("connections") or {}).values() for t in conn.get("tables") or []
                  if t.get("database") == "default"}
    for w in ((workload or {}).get("connections") or {}).values():
        for q in w.get("queries") or []:
            text = q.get("text") or ""
            if USER_MARK not in text:
                continue
            if re.search(rf"[a-z]Or{re.escape(USER_MARK)}\(", text):
                return "default"
            if any(m in in_default for m in re.findall(rf"{re.escape(USER_MARK)}\.`?(\w+)", text)):
                return "default"
    return ""


def unmask(text: str, word: str) -> str:
    """Put a masked word back: as a keyword after whitespace, capitalised inside a camel-case name (dictGetOrDefault),
    lower case before a dot (a database prefix)."""
    if not word or USER_MARK not in text:
        return text
    text = re.sub(rf"(?<=[a-z0-9]){re.escape(USER_MARK)}", word.capitalize(), text)
    text = re.sub(rf"{re.escape(USER_MARK)}(?=\.)", word, text)
    return text.replace(USER_MARK, word.upper())


def sandbox_ddl(create_sql: str, database: str, name: str) -> str:
    """A real ClickHouse definition as the sandbox can build it: no database prefix, no TTL, no storage settings."""
    sql = create_sql.strip()
    sql = re.sub(rf"(CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)`?{re.escape(database)}`?\.`?{re.escape(name)}`?", rf"\1{name}", sql, count=1, flags=re.I)
    sql = re.sub(r"\s+UUID\s+'[0-9a-f-]+'", "", sql, count=1, flags=re.I)
    sql = TTL_CLAUSE.sub("", sql)
    sql = strip_constraints(sql)
    m = SETTINGS_CLAUSE.search(sql)
    if m:
        kept = [s.strip() for s in re.split(r",\s*(?=\w+\s*=)", m.group(1)) if s.strip().split("=")[0].strip() in KEEP_SETTINGS]
        sql = sql[:m.start()] + (" SETTINGS " + ", ".join(kept) if kept else "")
    return sql


def strip_constraints(sql: str) -> str:
    """A ClickHouse definition without its CONSTRAINT ... CHECK / ASSUME entries: generated rows are not made to satisfy
    a production check (a document size bound refused the whole load), and a statement's plan does not depend on it."""
    out, i, depth = [], 0, 0
    while i < len(sql):
        ch = sql[i]
        if ch == "'":
            j = i + 1
            while j < len(sql) and not (sql[j] == "'" and sql[j - 1] != "\\"):
                j += 1
            out.append(sql[i:j + 1]); i = j + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if depth == 1 and ch == "," and re.match(r",\s*CONSTRAINT\s", sql[i:], re.I):
            j, d = i + 1, 1
            while j < len(sql):
                if sql[j] == "'":
                    k = j + 1
                    while k < len(sql) and sql[k] != "'":
                        k += 1
                    j = k + 1
                    continue
                if sql[j] == "(":
                    d += 1
                elif sql[j] == ")":
                    d -= 1
                    if d == 0:
                        break
                elif sql[j] == "," and d == 1:
                    break
                j += 1
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def production_resources(row: dict) -> dict:
    """A call site's production figures per run from the resource pull (match.resource_fields): `memory_per_run`
    {q50, q95, q99, max}, `cpu_ms_per_run` {q50, q95, max} (user + system), `threads_avg`. Empty for an older pull."""
    res = row.get("resources") or {}
    out: dict = {}
    mem = res.get("memory") or {}
    if all(mem.get(k) is not None for k in ("q50", "q99")):
        out["memory_per_run"] = {k: mem.get(k) for k in ("q50", "q95", "q99", "max")}
    cpu = res.get("cpu") or {}
    if cpu.get("counted") and cpu.get("q50_us") is not None:
        out["cpu_ms_per_run"] = {k: round(cpu[f"{k}_us"] / 1000, 3) for k in ("q50", "q95", "max") if cpu.get(f"{k}_us") is not None}
    if (res.get("threads") or {}).get("avg"):
        out["threads_avg"] = res["threads"]["avg"]
    return out


class Facts:
    negligible_share = NEGLIGIBLE_SHARE

    def __init__(self, catalog: dict | None, matchdata: dict | None, samples: dict | None, workload: dict | None = None):
        self.catalog, self.matchdata, self.samples, self.workload = catalog or {}, matchdata or {}, samples or {}, workload or {}
        self.out_dir: Path | None = None        # set by load(): where the workload file is, read only when a fact needs it
        self.masked = masked_word(self.catalog)

    def __bool__(self) -> bool:
        return bool(self.catalog.get("connections") or self.matchdata.get("engines"))

    # ---- catalog ---------------------------------------------------------
    def _read_by(self, engine: str) -> dict[str, int]:
        """`database.table` -> bytes the real workload read from it, from the matched query log."""
        out: dict[str, int] = {}
        for q in (self.match(engine) or {}).get("queries") or []:
            for name in q.get("tables") or []:
                out[name] = out.get(name, 0) + int(q.get("read_bytes") or 0)
        return out

    def tables(self, engine: str) -> dict[str, dict]:
        """short table name -> its catalog entry.

        A name in several databases resolves to the one the real workload reads (the most bytes read from it), and
        without a workload to the one with the most rows."""
        out: dict[str, dict] = {}
        read_by = self._read_by(engine)

        def weight(t: dict) -> tuple:
            return (read_by.get(f"{t.get('database', '')}.{t['name']}", 0), t.get("rows") or 0)

        for conn in (self.catalog.get("connections") or {}).values():
            if conn.get("engine") != engine:
                continue
            for t in conn.get("tables") or []:
                key = t["name"] if engine == "clickhouse" or t.get("schema", "public") == "public" else f"{t['schema']}.{t['name']}"
                seen = out.get(key)
                if seen is None or weight(t) > weight(seen):
                    out[key] = {**t, "ambiguous": seen is not None}
                else:
                    seen["ambiguous"] = True
        return out

    def column_sizes(self, engine: str, name: str) -> dict[str, dict]:
        """column -> {mean_bytes, compress_ratio, type, default_kind}: the real mean uncompressed size of a value and how
        well the column compresses. Empty when the server reports no per-column sizes (ClickHouse reports zero for every
        column of a table whose parts are all compact, and PostgreSQL has none here: its widths come from pg_stats)."""
        t = self.tables(engine).get(name.split(".")[-1] if engine == "clickhouse" else name)
        rows = int((t or {}).get("rows") or 0)
        if not t or rows <= 0:
            return {}
        out = {}
        for c in t.get("columns") or []:
            if engine == "postgres":
                if c.get("avg_width"):
                    out[c["name"]] = {"mean_bytes": float(c["avg_width"]), "compress_ratio": None, "type": c.get("type", ""),
                                      "default_kind": "MATERIALIZED" if c.get("generated") or c.get("identity") else ""}
                continue
            unc, comp = int(c.get("uncompressed_bytes") or 0), int(c.get("compressed_bytes") or 0)
            if unc <= 0:
                continue
            out[c["name"]] = {"mean_bytes": round(unc / rows, 1), "compress_ratio": round(unc / comp, 2) if comp else None,
                              "type": c.get("type", ""), "default_kind": c.get("default_kind", "")}
        return out

    def planner_stats(self, name: str) -> dict[str, dict]:
        """PostgreSQL: column -> {n_distinct, null_frac, correlation} as pg_stats has them (no data values).
        `n_distinct` is a count when positive and minus a share of the rows when negative, as the server stores it."""
        t = self.tables("postgres").get(name)
        return {c["name"]: {k: c.get(k) for k in ("n_distinct", "null_frac", "correlation")}
                for c in (t or {}).get("columns") or [] if c.get("n_distinct") is not None or c.get("null_frac") is not None}

    def table_shape(self, engine: str, name: str) -> dict | None:
        """The real table's sizes, for the sandbox table's fidelity grade, and its part layout when the pull has it."""
        t = self.tables(engine).get(name.split(".")[-1] if engine == "clickhouse" else name)
        if not t or not t.get("rows"):
            return None
        out = {k: int(t.get(k) or 0) for k in ("rows", "uncompressed_bytes", "bytes_on_disk", "parts", "partitions")}
        layout = self.part_layout(engine, name)
        if layout:
            out["layout"] = layout
        d = t.get("partition_parts") or {}
        rows, marks = sum(d.get("rows") or []), sum(d.get("marks") or [])
        if rows and marks:      # also for partitions that are not periods of time (no layout): the sandbox's granules follow it
            out["rows_per_mark"] = round(rows / marks, 1)
        return out

    def _table(self, engine: str, name: str) -> dict | None:
        return self.tables(engine).get(name.split(".")[-1] if engine == "clickhouse" else name)

    def partition_time(self, engine: str, name: str) -> dict | None:
        """How a table's partitions are periods of time: {unit, column, newest}. None when they are not, or when the pull
        has no per-partition detail (an older file, a server that refused the statement).

        `unit`: day, week, month or year, from the partition ids. `column`: the date or time column of the partition key
        (the first one). `newest`: the first day of the newest period."""
        t = self._table(engine, name) or {}
        ids = list((t.get("partition_parts") or {}).get("ids") or []) or list((t.get("partition_columns") or {}).get("ids") or [])
        unit = sizes.partition_unit(ids)
        if not unit:
            return None
        column = next((c["name"] for c in t.get("columns") or [] if c.get("in_partition_key") and "Date" in (c.get("type") or "")), None) \
            or next((c["name"] for c in t.get("columns") or [] if c.get("in_partition_key")), None)
        return {"unit": unit, "column": column, "newest": max(sizes.partition_day(p) for p in ids)}

    def part_layout(self, engine: str, name: str, keep: int = 400) -> dict | None:
        """The real parts per partition by age, newest first: {unit, parts: [n, ...], older, rows_per_mark, partitions}.

        `parts[i]` is the part count of the partition `i` periods before the newest (None where the real table has no
        such partition), for the `keep` newest periods; `older` is the average of the rest. None when the partitions
        are not periods of time: the table's average stays the only thing known."""
        t = self._table(engine, name) or {}
        d = t.get("partition_parts") or {}
        when = self.partition_time(engine, name)
        if not when or not d.get("ids"):
            return None
        by_back: dict[int, dict] = {}
        for pid, parts, rows, marks in zip(d["ids"], d.get("parts") or [], d.get("rows") or [], d.get("marks") or []):
            back = sizes.periods_back(when["unit"], when["newest"], sizes.partition_day(pid))
            seen = by_back.setdefault(back, {"partitions": 0, "parts": 0, "rows": 0, "marks": 0})
            seen["partitions"] += 1          # a tuple key gives several partitions per period: their part counts are averaged
            seen["parts"] += int(parts)
            seen["rows"] += int(rows)
            seen["marks"] += int(marks)
        per_period = {back: v["parts"] / v["partitions"] for back, v in by_back.items()}
        newest = [round(per_period[i], 1) if i in per_period else None for i in range(min(max(per_period) + 1, keep))]
        rest = [v for back, v in per_period.items() if back >= keep]
        rows, marks = sum(v["rows"] for v in by_back.values()), sum(v["marks"] for v in by_back.values())
        return {"unit": when["unit"], "parts": newest, "older": round(sum(rest) / len(rest), 1) if rest else None,
                "rows_per_mark": round(rows / marks, 1) if marks else None, "partitions": len(d["ids"])}

    def width_by_age(self, engine: str, name: str, max_bands: int = sizes.WIDTH_BANDS, tolerance: float = sizes.BAND_TOLERANCE) -> dict[str, dict]:
        """column -> {unit, column, bands, rows_reported, rows}: its mean size by the age of the row, from the real
        per-partition column sizes. Only columns whose bands differ from one another are returned.

        A partition whose parts report no size for a column (compact parts) is not counted: `rows_reported` over `rows`
        says how much of the table the bands were measured on."""
        t = self._table(engine, name) or {}
        d = t.get("partition_columns") or {}
        when = self.partition_time(engine, name)
        if not when or not when.get("column") or not d.get("ids"):
            return {}
        backs = [sizes.periods_back(when["unit"], when["newest"], sizes.partition_day(p)) for p in d["ids"]]
        out = {}
        for j, column in enumerate(d.get("columns") or []):
            points = [(back, int(cells[j][0]), int(cells[j][1])) for back, cells in zip(backs, d.get("cells") or [])
                      if j < len(cells) and cells[j]]
            rows, size = sum(p[1] for p in points), sum(p[2] for p in points)
            bands = sizes.age_bands(points, max_bands, tolerance)
            if rows and sizes.bands_matter(bands, size / rows):
                out[column] = {"unit": when["unit"], "column": when["column"], "bands": bands, "rows_reported": rows,
                               "rows": int(t.get("rows") or 0)}
        return out

    def production(self, engine: str, candidates: list[dict]) -> dict[str, dict]:
        """finding -> the per-run read profile the real query log measured, for candidates matched for sure."""
        load = self.site_load(engine)
        heaviest = self._heaviest_run(engine)
        out = {}
        for c in candidates:
            row = load.get(c.get("id"))
            if row and row.get("rows_read_per_run") is not None and row.get("executions"):
                out[c["finding"]] = {k: row.get(k) for k in ("rows_read_per_run", "bytes_read_per_run", "rows_returned_per_run",
                                                             "read_bytes", "executions", "aggregate")}
                # the spread of the runs, when the pull asked for it: fidelity.py then grades against the median run
                out[c["finding"]].update({k: row[k] for k in SPREAD_KEYS if row.get(k) is not None})
                top = max((heaviest.get(h, 0) for h in row.get("hashes") or []), default=0)
                if top:
                    out[c["finding"]]["max_bytes_read_per_run"] = top
                # what one run used in production (the resource pull): the CPU and memory grades, and the threads the
                # sandbox gives the shape's runs (fidelity.resource_check, bench.bench_candidate)
                out[c["finding"]].update(production_resources(row))
        return out

    def pg_settings(self) -> dict:
        """PostgreSQL's pulled settings (pg.check.settings) as the sandbox takes them: {work_mem_kb, hash_mem_multiplier}."""
        if not self.workload and self.out_dir is not None:
            self.workload = _read(self.out_dir, WORKLOAD_FILE) or {}
        for w in (self.workload.get("connections") or {}).values():
            st = w.get("settings") if w.get("engine") == "postgres" else None
            if isinstance(st, dict) and st.get("work_mem_bytes"):
                return {"work_mem_kb": int(st["work_mem_bytes"]) // 1024, "hash_mem_multiplier": st.get("hash_mem_multiplier")}
        return {}

    def _heaviest_run(self, engine: str) -> dict[str, int]:
        """query hash -> the most bytes one run of it read, from the workload file (the match file keeps sums only)."""
        if not self.workload and self.out_dir is not None:
            self.workload = _read(self.out_dir, WORKLOAD_FILE) or {}
        out: dict[str, int] = {}
        for w in (self.workload.get("connections") or {}).values():
            if w.get("engine", engine) != engine:
                continue
            for q in w.get("queries") or []:
                if q.get("max_read_bytes"):
                    out[q["hash"]] = int(q["max_read_bytes"])
        return out

    def definition(self, engine: str, name: str) -> dict | None:
        """A table definition the sandbox can build, from the real catalog. None for a table that is not a plain table."""
        t = self.tables(engine).get(name.split(".")[-1] if engine == "clickhouse" else name)
        if t is None or not t.get("create_sql"):
            return None
        if USER_MARK in t["create_sql"] and not self.masked:
            return None          # an older pull masked a word in it and nothing proves which: the agent assembles this one
        if engine == "clickhouse":
            if not LOADABLE.search(t.get("engine", "")):
                return None
            sql = sandbox_ddl(unmask(t["create_sql"], self.masked), t.get("database", ""), t["name"])
        else:
            from .postgres import quote_created_table
            sql = quote_created_table(t["create_sql"])     # a table named `user`: quoted, as PostgreSQL needs it
        return {"name": name.split(".")[-1] if engine == "clickhouse" else name, "create_sql": sql, "inferred": False,
                "basis": "The real table, read from the database catalog.", "source": REAL_CATALOG,
                "rows": int(t.get("rows") or 0), "bytes_on_disk": int(t.get("bytes_on_disk") or 0)}

    def definitions(self, engine: str, names: set[str]) -> list[dict]:
        found = [self.definition(engine, n) for n in sorted(names)]
        return [d for d in found if d]

    def table_note(self, engine: str, name: str, sizes: bool = True) -> str:
        """One line of real size facts for a prompt. `sizes=False` leaves out everything that tells how wide rows are."""
        t = self.tables(engine).get(name.split(".")[-1] if engine == "clickhouse" else name)
        if t is None:
            return ""
        bits = [f"{int(t.get('rows') or 0):,} rows"] + ([f"{(t.get('bytes_on_disk') or 0) / 1e9:.2f} GB on disk"] if sizes else [])
        if t.get("partitions"):
            bits.append(f"{t['partitions']} partitions" + (f" ({t['min_partition']} to {t['max_partition']})" if t.get("min_partition") else ""))
        heavy = sorted((c for c in t.get("columns") or [] if c.get("compressed_bytes")), key=lambda c: -c["compressed_bytes"])[:4]
        if heavy and sizes:
            bits.append("largest columns: " + ", ".join(f"{c['name']} {c['compressed_bytes'] / 1e9:.2f} GB" for c in heavy))
        if engine == "postgres" and (t.get("seq_scans") or t.get("index_scans")):
            bits.append(f"{t.get('seq_scans', 0):,} sequential scans, {t.get('index_scans', 0):,} index scans since statistics reset")
        return "real: " + "; ".join(bits)

    def rows(self, engine: str, name: str) -> int | None:
        t = self.tables(engine).get(name.split(".")[-1] if engine == "clickhouse" else name)
        return int(t["rows"]) if t is not None and t.get("rows") is not None else None

    def sampled(self, engine: str, name: str) -> dict | None:
        for conn in (self.samples.get("connections") or {}).values():
            if conn.get("engine") == engine:
                for t in conn.get("tables") or []:
                    if t.get("ok") and t["table"] == name.split(".")[-1]:
                        return t
        return None

    # ---- workload --------------------------------------------------------
    def match(self, engine: str) -> dict | None:
        return (self.matchdata.get("engines") or {}).get(engine)

    def site_load(self, engine: str, located: bool = False) -> dict[str, dict]:
        """site id -> measured load, for matches that are sure (exact or template).

        `located=True` adds call sites whose SQL is one piece of longer real statements (`part`). Their row is marked
        `located` and carries the load of the whole statements, with each statement's bytes given to one piece only
        (the heaviest first), so five pieces of one statement do not each claim all of it. `read_bytes` on such a row
        is that share; `statement_read_bytes` is what the statements read in total. The piece's own cost is not known."""
        m = self.match(engine) or {}
        out = {sid: row for sid, row in (m.get("sites") or {}).items() if row["match"] in ("exact", "template", "tag")}
        if not located:
            return out
        per_hash = {q["hash"]: q["read_bytes"] for q in m.get("queries") or []}
        claimed: set[str] = set()
        parts = sorted(((sid, row) for sid, row in (m.get("sites") or {}).items() if row["match"] == "part"),
                       key=lambda kv: (-kv[1]["read_bytes"], kv[0]))
        total = (m.get("workload") or {}).get("read_bytes") or 0
        for sid, row in parts:
            own = sum(per_hash.get(h, 0) for h in row.get("hashes") or [] if h not in claimed)
            claimed.update(row.get("hashes") or [])
            out[sid] = {**row, "located": True, "statement_read_bytes": row["read_bytes"], "read_bytes": own,
                        "share_of_read_bytes": round(own / total, 6) if total else 0.0,
                        "statement_share_of_read_bytes": row["share_of_read_bytes"]}
        return out

    def window(self, engine: str) -> str:
        m = self.match(engine) or {}
        if m.get("window_hours"):
            return f"last {m['window_hours']} h"
        return f"since {str(m.get('since') or '')[:10] or 'the last statistics reset'}"

    def load_text(self, engine: str, row: dict) -> str:
        if row.get("located"):
            return (f"located ({self.window(engine)}): this SQL is one piece of {row['shapes']} longer statement(s) that code assembles at run time. "
                    f"Together they ran {row['executions']:,} times and read {row['statement_read_bytes'] / 1e9:.2f} GB "
                    f"({row['statement_share_of_read_bytes']:.2%} of all bytes read by queries). How much of that this piece causes is not "
                    "known: read the function that joins the pieces to build the whole statement before judging it.")
        per_day = f", {row['executions_per_day']:,.0f} a day" if row.get("executions_per_day") else ""
        shape = ""
        if row.get("rows_read_per_run") is not None:
            per_returned = f"{row['rows_read_per_row_returned']:,.0f} rows read per row returned" if row.get("rows_read_per_row_returned") else "returns no rows"
            shape = (f"; per run {row['rows_read_per_run']:,.0f} rows and {row['bytes_read_per_run'] / 1e6:,.1f} MB read, "
                     f"{row.get('rows_returned_per_run') or 0:,.0f} rows returned ({per_returned}"
                     + (", an aggregate by its shape, where that is expected" if row.get("aggregate") else "")
                     + (f"; {row['bytes_read_per_row_read']:,.0f} bytes per row read)" if row.get("bytes_read_per_row_read") else ")"))
        return (f"measured ({self.window(engine)}): {row['executions']:,} executions{per_day}, {row['read_bytes'] / 1e9:.2f} GB read in total, "
                f"avg {row['avg_ms']:.0f} ms, p95 {row.get('p95_ms') or 0:.0f} ms, {row['share_of_read_bytes']:.2%} of all bytes read by queries"
                + shape + ("" if row["match"] == "exact" else " (matched through a query template)"))

    def evidence_tier(self, engine: str, table_definitions: list[dict], fallback: str) -> str:
        """The run's evidence tier: what was real and what was generated."""
        if not table_definitions or not all(d.get("source") == REAL_CATALOG for d in table_definitions):
            return fallback
        return TIER_SCHEMA_AND_WORKLOAD if self.match(engine) else TIER_SCHEMA


def load(out_dir: Path) -> Facts:
    facts = Facts(_read(out_dir, CATALOG_FILE), _read(out_dir, MATCH_FILE), _read(out_dir, SAMPLE_FILE), None)
    facts.out_dir = out_dir
    return facts


# What the capability check may say in an upload. Everything is chosen from these fixed words: nothing the server
# returned is passed through, so an object name, an address or an account can not ride along.
WRITE_KINDS = ("ALL", "INSERT", "ALTER", "ALTER TABLE", "ALTER UPDATE", "ALTER DELETE", "ALTER COLUMN", "ALTER INDEX", "ALTER VIEW",
               "ALTER DATABASE", "ALTER USER", "ALTER ROLE", "CREATE", "CREATE DATABASE", "CREATE TABLE", "CREATE VIEW", "CREATE DICTIONARY",
               "CREATE TEMPORARY TABLE", "CREATE FUNCTION", "CREATE USER", "CREATE ROLE", "DROP", "DROP DATABASE", "DROP TABLE", "DROP VIEW",
               "DROP DICTIONARY", "DROP USER", "DROP ROLE", "TRUNCATE", "OPTIMIZE", "SYSTEM", "KILL QUERY", "ACCESS MANAGEMENT", "GRANT",
               "superuser", "create role", "create database", "create schema", "write to tables")
_WRITE_FAMILIES = ("ALTER", "CREATE", "DROP", "INSERT", "TRUNCATE", "OPTIMIZE", "SYSTEM", "KILL QUERY", "ACCESS MANAGEMENT", "GRANT", "ALL")
READ_ONLY_HOW = {"clickhouse": "readonly setting on every request, enforced by the server",
                 "postgres": "read-only session (default_transaction_read_only), confirmed by the server"}
WORKLOAD_SOURCES = ("query_log on every replica", "query_log", "pg_stat_statements")


def write_kind(text) -> str:
    """One privilege word from the fixed list, or "" for anything else. `INSERT ON db.t` is INSERT; a name is never kept."""
    if not isinstance(text, str):
        return ""
    word = " ".join(text.split())
    if word in WRITE_KINDS:
        return word
    if re.match(r"write to \d+ of \d+ tables$", word):
        return "write to tables"
    upper = word.upper()
    return next((f for f in sorted(_WRITE_FAMILIES, key=len, reverse=True) if upper == f or upper.startswith(f + " ")), "")


def capability_fields(conn: dict, pulled_at, sampled: bool) -> dict:
    """The capability check of one connection as an upload may carry it: booleans, a date and fixed words."""
    cap = conn.get("capabilities") or {}
    engine = conn.get("engine", "")
    out: dict = {}
    if isinstance(cap.get("account_can_write"), bool):
        out["account_can_write"] = cap["account_can_write"]
        out["write_access_kinds"] = list(dict.fromkeys(k for k in (write_kind(x) for x in cap.get("write_access_kinds") or []) if k))[:40]
    if cap.get("read_only_enforced") is True and engine in READ_ONLY_HOW:
        out["read_only_how"] = READ_ONLY_HOW[engine]
    source = cap.get("workload_source")
    if cap.get("workload") is True and isinstance(source, str):
        out["workload_source"] = next((w for w in WORKLOAD_SOURCES if source.startswith(w)), "query log")
    # tier C: PostgreSQL 16+ can plan without executing; never for ClickHouse. Tier D: reported only when it was used.
    out["plans"] = engine == "postgres" and isinstance(cap.get("plans"), str) and cap["plans"].startswith("EXPLAIN (GENERIC_PLAN)")
    if sampled:
        out["sample"] = True
    if isinstance(pulled_at, str):
        try:
            out["pulled_at"] = datetime.fromisoformat(pulled_at.strip().replace("Z", "+00:00")).isoformat()
        except ValueError:
            pass
    return out


SPREAD_METHODS = ("exact", "tdigest")


def _amount(value, most: float | None = None) -> float | int | None:
    """A finite number of zero or more (at most `most`), or None for anything else: text, a list, NaN, a boolean."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value in (float("inf"), float("-inf")):
        return None
    return value if value >= 0 and (most is None or value <= most) else None


NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_$]{0,126}(?:\.[A-Za-z0-9_$]{1,127}){1,3}")   # table.column, table.projection, table.nested.field


def names_upload(values, databases: set[str] | frozenset = frozenset(), tables: set[str] | frozenset = frozenset(),
                 most: int = 200) -> list[str] | None:
    """Column or projection names as an upload may carry them: `table.column`, plain identifiers only, never one that starts
    with a database name, and (when the catalog's table names are given) only names of those tables. None when the value is
    not a list; a name that does not fit is left out, not passed through."""
    if not isinstance(values, list):
        return None
    lower = {d.lower() for d in databases}
    out = [v for v in values if isinstance(v, str) and NAME.fullmatch(v) and v.split(".", 1)[0].lower() not in lower
           and (not tables or v.split(".", 1)[0] in tables)]
    return list(dict.fromkeys(out))[:most]


def spread_upload(row: dict, databases: set[str] | frozenset = frozenset(), tables: set[str] | frozenset = frozenset()) -> dict:
    """The spread of a call site's runs as an upload may carry it: numbers, and the method as one of two fixed words.

    Rebuilt field by field from the match file, never passed through: whatever else a file holds under these keys
    (text, a name, a nested object) is dropped. Per-partition detail is not here at all: it stays in db_catalog.json.
    The column and projection names a site read are names only (`names_upload`), never with a database."""
    out: dict = {}
    sp = row.get("spread")
    if isinstance(sp, dict):
        triples = {k: [_amount(v) for v in sp[k]] if isinstance(sp.get(k), list) and len(sp[k]) == 3 else None
                   for k in ("rows_read", "bytes_read", "rows_returned")}
        if all(t is not None and None not in t for t in triples.values()):
            out["spread"] = {**triples, "method": sp.get("method") if sp.get("method") in SPREAD_METHODS else ""}
            for key, most in (("shapes", None), ("of_executions", 1.0)):
                if _amount(sp.get(key), most) is not None:
                    out["spread"][key] = sp[key]
    for key, most in (("no_result_share", 1.0), ("no_read_share", 1.0), ("selected_parts_per_run", None), ("selected_marks_per_run", None),
                      ("selected_parts_total_per_run", None), ("selected_marks_total_per_run", None), ("selected_ranges_per_run", None),
                      ("empty_run_bytes", None), ("empty_run_rows", None), ("result_run_bytes", None), ("runs_per_statement", None),
                      ("active_minutes", None), ("repeats_window_hours", None), ("projection_run_share", 1.0)):
        if _amount(row.get(key), most) is not None:
            out[key] = row[key]
    for key in ("columns_read", "projections_used"):
        names = names_upload(row.get(key), databases, tables)
        if names is not None:
            out[key] = names
    return out


def _n(value, most: float | None = None):
    got = _amount(value, most)
    return None if got is None else (round(got, 4) if isinstance(got, float) else got)


def _drop_none(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


def resources_measured(row: dict, ctx: dict | None, source_key: str = "source") -> dict:
    """What production measured of a call site's CPU, memory, time, spill and threads, as
    an upload may carry it: rebuilt number by number from the match file (resource_fields) and the pull's context (`ctx`:
    the engine's db_match entry: window_hours, resources {window_hours, totals}, memory, failures, capacity, facts).

      cpu     {typical_ms, p95_ms, max_ms, mean_ms, seconds_per_day, share, cores, source}: user + system. Shares and days are
              over the window CPU was summed over (resources.window_hours, cut to a number of log rows). PostgreSQL:
              only with pg_stat_kcache (mean per run since the statistics reset; no quantiles)
      memory  {typical_bytes, p95_bytes, p99_bytes, max_bytes, mean_bytes, held_gb_hours_per_day, held_share, limit_stops,
              source}: the memory tracker's peak of one run (ClickHouse only). A peak is not additive: no share of peaks.
              Memory held is peak x time summed (an upper bound). `mean_bytes` is the log's mean per run (every pull).
      time    {total_ms, typical_ms, p95_ms, max_ms}
      io      {wait_share, disk_read_bytes_per_day}: the share of a run's CPU and disk-wait time spent waiting on disk
      spill   {runs_share, bytes_per_day} (ClickHouse); PostgreSQL `temp_bytes_per_run`
      threads_avg, and PostgreSQL busy_ms_per_run (run time minus disk waits: an upper bound of CPU), max_ms
    Every figure the pull did not have is absent, never zero."""
    ctx = ctx or {}
    res = row.get("resources") or {}
    executions = int(row.get("executions") or 0)
    out: dict = {}
    hours = ctx.get("window_hours")
    days = float(hours) / 24 if isinstance(hours, (int, float)) and hours > 0 else None
    cpu_window = (ctx.get("resources") or {}).get("window_hours")
    cpu_days = float(cpu_window) / 24 if isinstance(cpu_window, (int, float)) and cpu_window > 0 else None
    by_kind = ((ctx.get("resources") or {}).get("totals") or {}).get("by_kind") or []
    cpu = res.get("cpu") or {}
    if cpu.get("counted"):
        total_us = int(cpu.get("user_us") or 0) + int(cpu.get("system_us") or 0)
        runs = int(cpu.get("runs") or 0) or (executions if cpu.get("source") == "pg_stat_kcache" else 0)
        all_us = sum(int(k.get("cpu_us") or 0) for k in by_kind if isinstance(k, dict))
        per_day = total_us / 1e6 / cpu_days if cpu_days and cpu.get("source") != "pg_stat_kcache" else None
        source = cpu.get("source") if cpu.get("source") in ("profile_events", "pg_stat_kcache") else "profile_events"
        out["cpu"] = _drop_none({
            "typical_ms": _n(cpu["q50_us"] / 1000) if cpu.get("q50_us") is not None else None,
            "p95_ms": _n(cpu["q95_us"] / 1000) if cpu.get("q95_us") is not None else None,
            "max_ms": _n(cpu["max_us"] / 1000) if cpu.get("max_us") is not None else None,
            "mean_ms": _n(total_us / runs / 1000) if runs else None,
            "seconds_per_day": _n(per_day) if per_day is not None else None,
            "share": _n(min(total_us / all_us, 1.0)) if all_us and source == "profile_events" else None,
            "cores": _n(per_day / 86400) if per_day is not None else None,
            source_key: source})
    mem = res.get("memory") or {}
    if row.get("max_memory") is not None or mem:
        held = None
        if mem.get("byte_ms") is not None and days:
            held = float(mem["byte_ms"]) / (1e9 * 3.6e6) / days          # byte-milliseconds to GB-hours, a day
        all_held = sum(float(k.get("memory_byte_ms") or 0) for k in by_kind if isinstance(k, dict))
        share = None
        if mem.get("byte_ms") and all_held and hours and cpu_window:
            # both as rates: the shape's over the whole window, the total over the window CPU was summed over
            share = min((float(mem["byte_ms"]) / float(hours)) / (all_held / float(cpu_window)), 1.0)
        stops = (res.get("failures") or {}).get("memory_limit")
        if stops is None and isinstance(ctx.get("failures"), dict):
            stops = 0                     # the pull counted failures and this shape had none
        out["memory"] = _drop_none({
            "typical_bytes": _n(mem.get("q50")), "p95_bytes": _n(mem.get("q95")), "p99_bytes": _n(mem.get("q99")),
            "max_bytes": _n(mem.get("max") if mem.get("max") is not None else row.get("max_memory")),
            "mean_bytes": _n(row.get("avg_memory")),
            "held_gb_hours_per_day": _n(held) if held is not None else None, "held_share": _n(share) if share is not None else None,
            "limit_stops": _n(stops), source_key: "query_log"})
    dur = res.get("duration") or {}
    time_ = _drop_none({"total_ms": _n(row.get("total_ms")), "typical_ms": _n(dur.get("q50")), "p95_ms": _n(dur.get("q95")),
                        "max_ms": _n(dur.get("max") if dur.get("max") is not None else row.get("max_ms"))})
    if time_:
        out["time"] = time_
    io_wait = cpu.get("io_wait_us")
    if io_wait is not None and cpu.get("counted"):
        busy = int(cpu.get("user_us") or 0) + int(cpu.get("system_us") or 0) + int(io_wait)
        out["io"] = _drop_none({"wait_share": _n(int(io_wait) / busy) if busy else None,
                                "disk_read_bytes_per_day": _n(res["disk_read_bytes"] / cpu_days) if res.get("disk_read_bytes") is not None and cpu_days else None})
    elif res.get("read_wait_ms") is not None and row.get("total_ms"):
        out["io"] = {"wait_share": _n(min((float(res["read_wait_ms"]) + float(res.get("write_wait_ms") or 0)) / float(row["total_ms"]), 1.0))}
    spill = res.get("spill") or {}
    if spill and cpu.get("runs"):
        out["spill"] = _drop_none({"runs_share": _n(min(int(spill.get("runs") or 0) / int(cpu["runs"]), 1.0)),
                                   "bytes_per_day": _n(int(spill.get("bytes") or 0) / cpu_days) if cpu_days else None})
    if (res.get("threads") or {}).get("avg") is not None:
        out["threads_avg"] = _n(float(res["threads"]["avg"]))
    if executions and res.get("busy_ms") is not None:
        out["busy_ms_per_run"] = _n(float(res["busy_ms"]) / executions)
    slowest = dur.get("max") if dur.get("max") is not None else row.get("max_ms")
    if slowest is not None:            # the slowest run: PostgreSQL's max_exec_time (every pull), ClickHouse's from ch.workload.memory
        out["max_ms"] = _n(float(slowest))
    if row.get("result_bytes") is not None and executions:
        # ClickHouse result_bytes: what one run sends back, and a day of it
        out["result"] = _drop_none({"bytes_per_run": _n(int(row["result_bytes"]) / executions),
                                    "bytes_per_day": _n(int(row["result_bytes"]) / days) if days else None})
    temp = res.get("temp_bytes") if res.get("temp_bytes") is not None else (int(row["temp_blocks"]) * 8192 if row.get("temp_blocks") is not None else None)
    if temp is not None and executions:
        out["temp_bytes_per_run"] = _n(temp / executions)
    return out


def resources_context_upload(m: dict | None) -> dict:
    """The pull's resource context of one engine as an upload may carry it (`database.workload[]`): resources {window_hours,
    shapes, totals}, pressure, capacity, facts. Numbers and fixed words only."""
    m = m or {}
    out: dict = {}
    r = m.get("resources")
    if isinstance(r, dict):
        out["resources"] = _drop_none({"window_hours": _n(r.get("window_hours")), "shapes": _n(r.get("shapes")),
                                       "since_reset": True if r.get("since_reset") else None})
        by_kind = ((r.get("totals") or {}).get("by_kind")) if isinstance(r.get("totals"), dict) else None
        if isinstance(by_kind, list):
            out["resources"]["totals"] = {"by_kind": [_drop_none({"kind": k["kind"] if isinstance(k.get("kind"), str) and re.fullmatch(r"[A-Za-z]{1,40}", k["kind"]) else "",
                                                                  "runs": _n(k.get("runs")), "cpu_us": _n(k.get("cpu_us")),
                                                                  "memory_byte_ms": _n(k.get("memory_byte_ms")), "max_memory": _n(k.get("max_memory"))})
                                                      for k in by_kind if isinstance(k, dict)][:50]}
        elif isinstance(r.get("totals"), dict):
            out["resources"]["totals"] = _drop_none({k: _n(r["totals"].get(k)) for k in ("executions", "total_ms", "read_wait_ms", "write_wait_ms",
                                                                                         "temp_bytes", "wal_bytes")})
    p = m.get("pressure")
    if isinstance(p, dict):
        out["pressure"] = _drop_none({k: _n(p.get(k)) for k in ("minutes", "running_q50", "running_q95", "running_max", "held_bytes_q50",
                                                                 "held_bytes_q95", "held_bytes_max", "window_hours")})
    c = m.get("capacity")
    if isinstance(c, dict):
        out["capacity"] = _drop_none({k: _n(c.get(k)) for k in ("memory_total_bytes", "memory_limit_bytes", "cores", "max_concurrent_queries")})
    st = m.get("settings")
    if isinstance(st, dict):          # PostgreSQL pg.check.settings: numbers and on/off only
        out["capacity"] = {**out.get("capacity", {}), **_drop_none({
            k: (st.get(k) if isinstance(st.get(k), bool) else _n(st.get(k))) for k in (
                "work_mem_bytes", "hash_mem_multiplier", "shared_buffers_bytes", "max_connections", "max_parallel_workers_per_gather",
                "track_io_timing", "track_planning", "jit", "block_size")})}
    f = m.get("facts")
    if isinstance(f, dict):
        out["facts"] = {"cpu": f.get("cpu") if f.get("cpu") in ("profile_events", "pg_stat_kcache", "none") else "none",
                        "memory": f.get("memory") if f.get("memory") in ("query_log", "none") else "none",
                        "io_wait": bool(f.get("io_wait"))}
    fl = m.get("failures")
    if isinstance(fl, dict):
        other = fl.get("other_shapes") or {}
        out["failures"] = _drop_none({"window_hours": _n(fl.get("window_hours")), "shapes": _n(fl.get("shapes")),
                                      "other_shapes": _drop_none({k: _n(other.get(k)) for k in ("shapes", "runs", "memory_limit", "timeout")})})
    return out


INSERT_FIELDS = ("inserts", "written_rows", "written_bytes", "median_written_rows", "total_ms")


def inserts_by_table(workload: dict | None) -> dict[str, dict]:
    """table name (no database) -> what INSERT statements wrote to it in the pulled window, summed over databases; the
    median of one insert is the largest of the databases'. Numbers only. Empty for a pull without ch.workload.inserts."""
    out: dict[str, dict] = {}
    for w in ((workload or {}).get("connections") or {}).values():
        for r in w.get("inserts") or []:
            name = r.get("table")
            if not isinstance(name, str) or not name or not all(_amount(r.get(k)) is not None for k in INSERT_FIELDS):
                continue
            seen = out.setdefault(name, {k: 0 for k in INSERT_FIELDS})
            for k in INSERT_FIELDS:
                seen[k] = max(seen[k], r[k]) if k == "median_written_rows" else seen[k] + r[k]
    return out


TAG_TEXT = re.compile(r"[A-Za-z0-9_.:/-]{1,80}")


def upload_summary(out_dir: Path, include_unmatched_text: bool = False, observed_text: bool = True, text_max_chars: int = 20_000) -> dict | None:
    """What of the real-database files a push may carry: counts and sizes, the call-site tags, and (unless `observed_text` is
    off, `[push] observed_text`) the normalized text of each pulled statement. Never a definition, a host, an account or a
    database name: the server already replaced every literal with `?`, and database prefixes are removed here.

    `include_unmatched_text` adds the normalized text of real queries that match no call site under its older name
    (`unmatched_queries`), for consoles that read it."""
    catalog, matchdata = _read(out_dir, CATALOG_FILE), _read(out_dir, MATCH_FILE)
    if not catalog and not matchdata:
        return None
    out: dict = {"schema_version": 1, "connections": [], "tables": [], "workload": {}}
    sampled = {name for name, c in ((_read(out_dir, SAMPLE_FILE) or {}).get("connections") or {}).items() if c.get("tables")}
    from ..observed import _databases, strip_databases
    databases = _databases(catalog or {})
    workload = _read(out_dir, WORKLOAD_FILE)
    inserts = inserts_by_table(workload)
    known_tables = {t["name"] for conn in ((catalog or {}).get("connections") or {}).values() for t in conn.get("tables") or [] if t.get("name")}
    for name, conn in ((catalog or {}).get("connections") or {}).items():
        cap = conn.get("capabilities") or {}
        version = conn.get("version", "")
        out["connections"].append({"engine": conn.get("engine", "") if conn.get("engine") in ("clickhouse", "postgres") else "",
                                   # the leading number only: a server's version string can name a build host or a distribution
                                   "version": (re.match(r"\d+(?:\.\d+){0,4}", version) or [""])[0] if isinstance(version, str) else "",
                                   "read_only_enforced": bool(cap.get("read_only_enforced")), "catalog": bool(cap.get("catalog")),
                                   "workload": bool(cap.get("workload")),
                                   **capability_fields(conn, (catalog or {}).get("generated_at"), name in sampled)})
        for t in conn.get("tables") or []:
            out["tables"].append({"name": t["name"], "engine": conn.get("engine", ""), "table_engine": t.get("engine", ""),
                                  "rows": int(t.get("rows") or 0), "bytes_on_disk": int(t.get("bytes_on_disk") or 0),
                                  "parts": int(t.get("parts") or 0), "partitions": int(t.get("partitions") or 0),
                                  "columns": len(t.get("columns") or []),
                                  # what INSERT statements wrote to it in the pulled window (ch.workload.inserts): numbers only
                                  **({"inserts": inserts[t["name"]]} if t["name"] in inserts else {})})
    texts: dict[str, str] = {}
    if include_unmatched_text or observed_text:
        for w in ((workload or {}).get("connections") or {}).values():
            texts.update({q["hash"]: strip_databases(q.get("text", ""), databases) for q in w.get("queries") or []})
    for engine, m in ((matchdata or {}).get("engines") or {}).items():
        unmatched = [q for q in m.get("queries") or [] if q["match"] == "none"]
        entry = {
            "window_hours": m.get("window_hours"), "since": m.get("since", ""), "workload": m.get("workload"), "rates": m.get("rates"),
            "sites_matched": m.get("sites_matched"),
            # a site's CPU, memory, time and spill under the names findings[].measured uses (resources_measured), rebuilt, never passed
            "sites": {sid: {**{k: v for k, v in row.items() if k != "hashes" and k not in SPREAD_KEYS and k != "resources"},
                            **spread_upload(row, databases, known_tables),
                            **resources_measured(row, m)}
                      for sid, row in (m.get("sites") or {}).items()},
            **resources_context_upload(m),
            "unmatched": {"shapes": len(unmatched), "executions": sum(q["executions"] for q in unmatched),
                          "read_bytes": sum(q["read_bytes"] for q in unmatched)},
        }
        if include_unmatched_text:
            entry["unmatched_queries"] = [{"hash": q["hash"], "executions": q["executions"], "read_bytes": q["read_bytes"],
                                           "avg_ms": q["avg_ms"], "tables": q["tables"], "normalized_text": texts.get(q["hash"], "")[:4000]}
                                          for q in sorted(unmatched, key=lambda q: -q["read_bytes"])[:200]]
        # the tag -> call site link: only tags the pattern allows, with the call sites they placed the statement at
        tagged = [q for q in m.get("queries") or [] if q.get("tags")]
        if tagged:
            entry["tags"] = [{"hash": q["hash"], "tags": [t for t in q["tags"] if isinstance(t, str) and TAG_TEXT.fullmatch(t)][:10],
                              "match": q["match"], "site_ids": list(q.get("site_ids") or [])[:20] if q["match"] == "tag" else [],
                              "executions": int(q["executions"]), "read_bytes": int(q["read_bytes"])} for q in tagged]
        if observed_text:
            # [push] observed_text (default on): every pulled statement as the server normalized it, so the console can show it
            entry["observed_queries"] = [{"hash": q["hash"], "match": q["match"], "executions": q["executions"], "read_bytes": q["read_bytes"],
                                          "avg_ms": q.get("avg_ms"), "tables": q.get("tables") or [],
                                          "normalized_text": texts.get(q["hash"], "")[:max(int(text_max_chars), 0)]}
                                         for q in sorted(m.get("queries") or [], key=lambda q: -q["read_bytes"]) if texts.get(q["hash"])]
        out["workload"][engine] = entry
    return out
