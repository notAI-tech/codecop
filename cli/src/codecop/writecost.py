"""The write side of a table-level variant: what an index, a projection or a new sorting key costs on every insert.

A table-level variant reads less, and makes every insert into the table do more. The read gain is the benchmark's
verdict (bench.verdict); the insert side is measured here, beside it, and never folded into that verdict:

  1. a source of the same rows: up to `insert_rows` rows of the loaded table (and at most `insert_sample_bytes` of
     uncompressed data), copied once into a staging table, numbered;
  2. two empty tables: one with the table's own definition (`CREATE TABLE ... AS`, which keeps its indexes and
     projections), one with the variant's setup applied to it (the index or projection added, or the re-keyed copy's
     definition);
  3. the same rows inserted into both, in `insert_blocks` inserts, alternating baseline and variant so that a busy
     server slows both alike;
  4. what each side took: insert time (sum of query_duration_ms), bytes written (query_log written_bytes), and after the
     inserts the active parts and bytes on disk.

The ratios (`insert_time_ratio`, `written_bytes_ratio`, `storage_ratio`) are variant over baseline. What decides a
finding is in blockers.py (`insert_cost_rule`): a table-level variant that reads less is Fixed only when its insert side
was measured and stays within `[bench] insert_cost_max_time_ratio` and `insert_cost_max_storage_ratio`; above either it
is a trade-off ("Needs another fix", `fix_costs_inserts`), never counted as fixed. `[bench] insert_cost = false` turns the
measurement off (then a table-level win says its insert side was not measured).

PostgreSQL (`measure_postgres`, an index variant): the same harness on two empty copies made with
`CREATE TABLE ... (LIKE t INCLUDING ALL)` (the table's own indexes, defaults and identity), the variant's index added
to one. Each batch is `EXPLAIN (ANALYZE, WAL, FORMAT JSON) INSERT ... SELECT` of the same rows, alternating sides:
execution time, WAL bytes (the plan's own count; `pg_current_wal_insert_lsn` deltas when the server has no WAL option),
and after the inserts the size on disk of each copy and of the new index. The ratios and the rule are the same; the
WAL ratio is reported beside them and decides only when `insert_cost_max_wal_ratio` is set above 0 (off by default).

Insert time on PostgreSQL is noisy at this size (one index can measure well apart across runs), so a verdict near the
limit flipped from run to run. The batches are therefore repeated `insert_rounds` times (both copies emptied between
rounds; the side that goes first alternates per batch and per round): `insert_time_ratio` is the median of the rounds'
ratios and `insert_time_ratio_range` [lowest, highest] their spread. The limit decides on the whole spread: within only
when the highest round is within it, over when the lowest round is over it. When the limit lies inside the spread the
outcome is a trade-off labelled "insert cost near the limit" (`near_limit`, reason `insert_cost_near_limit`): never
fixed, so the verdict does not flip with the noise.
"""

from __future__ import annotations

import re
import time
import uuid

from .engines.base import QueryError

DEFAULTS = {"insert_cost": True, "insert_rows": 200_000, "insert_sample_bytes": 256_000_000, "insert_blocks": 10,
            "insert_cost_max_time_ratio": 1.5, "insert_cost_max_storage_ratio": 1.5, "insert_cost_max_wal_ratio": 0.0,
            "insert_rounds": 3,
            # a band around the insert time limit (a share of it): a measured spread that reaches into it is "insert cost near
            # the limit" (a trade-off, never fixed), so the noise of rounds near the limit no longer flips fixed / trade-off
            "insert_cost_band": 0.15}
TABLE_LEVEL_KINDS = ("skip_index", "projection", "ordering_key")
PG_TABLE_LEVEL_KINDS = ("index",)
ADD = re.compile(r"^\s*ALTER\s+TABLE\s+([`\"\w.]+)\s+(ADD\s+(?:INDEX|PROJECTION)\b.*)$", re.I | re.S)
MATERIALIZE = re.compile(r"^\s*ALTER\s+TABLE\s+[`\"\w.]+\s+MATERIALIZE\s+(?:INDEX|PROJECTION)\b", re.I)
CREATE = re.compile(r"^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([`\"\w.]+)(.*)$", re.I | re.S)
INSERT = re.compile(r"^\s*INSERT\s+INTO\b", re.I)


def settings_of(config: dict | None) -> dict:
    out = dict(DEFAULTS)
    for k, d in DEFAULTS.items():
        v = (config or {}).get(k)
        if v is None:
            continue
        if isinstance(d, bool):
            if isinstance(v, bool):
                out[k] = v
        elif isinstance(v, (int, float)) and not isinstance(v, bool) and (v > 0 or (k in ("insert_cost_max_wal_ratio", "insert_cost_band") and v >= 0)):
            out[k] = type(d)(v)
    return out


def table_level(variant: dict, engine: str = "clickhouse") -> bool:
    return variant.get("kind") in (PG_TABLE_LEVEL_KINDS if engine == "postgres" else TABLE_LEVEL_KINDS)


def _bare(name: str) -> str:
    return name.strip("`\"").split(".")[-1]


def variant_setup(setup_sql: list[str], table: str, target: str) -> tuple[str | None, list[str]] | None:
    """(CREATE for the variant table or None to copy the table's own, the ALTERs to run on it) with every name of the
    table (or of the re-keyed copy) replaced by `target`. None when the setup holds something this can not replay."""
    create, alters = None, []
    for stmt in setup_sql or []:
        s = stmt.strip().rstrip(";")
        if not s:
            continue
        m = ADD.match(s)
        if m and _bare(m.group(1)).lower() == table.lower():
            alters.append(f"ALTER TABLE {target} {m.group(2)}")
            continue
        if MATERIALIZE.match(s) or INSERT.match(s):
            continue            # the table is empty; the rows are inserted after the setup
        m = CREATE.match(s)
        if m and create is None:
            rest = re.sub(rf"(\bAS\s+)[`\"]?{re.escape(table)}[`\"]?(?=\s|$)", rf"\1{table}", m.group(2), count=1, flags=re.I)
            create = f"CREATE TABLE {target}{rest}"
            continue
        return None
    return create, alters


def measure(sb, table: str, setup_sql: list[str], settings: dict, log=lambda msg: None) -> dict:
    """The insert side of one table-level variant on `table` (already loaded in the sandbox). Always returns a record:
    {measured: False, reason} when it could not be measured."""
    if getattr(sb, "engine", "") == "postgres":
        return measure_postgres(sb, table, setup_sql, settings)
    cfg = settings_of(settings)
    name = _bare(table)
    plan = variant_setup(setup_sql, name, "codecop_wc_var")
    if plan is None:
        return {"measured": False, "reason": "setup_not_replayable"}
    tag = uuid.uuid4().hex[:8]
    src, base, var = f"codecop_wc_src_{tag}", f"codecop_wc_base_{tag}", f"codecop_wc_var_{tag}"
    create, alters = plan
    create = create.replace("codecop_wc_var", var, 1) if create else None
    alters = [a.replace("codecop_wc_var", var, 1) for a in alters]
    try:
        # a table whose unread columns hold filler (bench.ReadColumns) has a sample of rows with full content: the
        # inserts are measured on it, so a filled row's cheaper compression does not make an index look dearer
        full = (getattr(sb, "full_width", None) or {}).get(table) or (getattr(sb, "full_width", None) or {}).get(name)
        source = full or name
        stats = sb.table_stats(source)
        rows = int(stats.get("rows") or 0)
        if rows <= 0:
            return {"measured": False, "reason": "table_empty"}
        width = float(stats.get("uncompressed") or 0) / rows if rows else 0.0
        n = min(rows, int(cfg["insert_rows"]), int(cfg["insert_sample_bytes"] / width) if width > 0 else rows)
        n = max(n, 1)
        sb.execute(f"CREATE TABLE {src} ENGINE = MergeTree ORDER BY codecop_n AS SELECT *, rowNumberInAllBlocks() AS codecop_n FROM {source} LIMIT {n}")
        sb.execute(f"CREATE TABLE {base} AS {name}")
        if create:
            sb.execute(create)
        else:
            sb.execute(f"CREATE TABLE {var} AS {name}")
        if alters:
            sb.apply_setup(alters)
        blocks = max(int(cfg["insert_blocks"]), 1)
        ids = {"base": [], "var": []}
        for k in range(blocks):
            for side, target in (("base", base), ("var", var)):
                qid = f"codecop-wc-{tag}-{side}-{k}"
                sb._http(f"INSERT INTO {target} SELECT * EXCEPT codecop_n FROM {src} WHERE codecop_n % {blocks} = {k}", None,
                         {"query_id": qid, "log_queries": 1, "insert_deduplicate": 0, "max_insert_threads": 1, "async_insert": 0})
                ids[side].append(qid)
        sb._http("SYSTEM FLUSH LOGS")
        out = {"measured": True, "rows": n, "blocks": blocks, "basis": "the same rows inserted into the table as it is and with the variant"}
        for side, target in (("base", base), ("var", var)):
            r = sb.rows("SELECT sum(query_duration_ms) AS ms, sum(written_rows) AS wrows, sum(written_bytes) AS wbytes, max(memory_usage) AS mem "
                        "FROM system.query_log WHERE type = 'QueryFinish' AND query_id LIKE {p:String}", {"p": f"codecop-wc-{tag}-{side}-%"})
            st = sb.table_stats(target)
            row = r[0] if r else {}
            out["baseline" if side == "base" else "variant"] = {
                "insert_ms": float(row.get("ms") or 0), "written_rows": int(row.get("wrows") or 0), "written_bytes": int(row.get("wbytes") or 0),
                "memory_bytes": int(row.get("mem") or 0), "parts": int(st.get("parts") or 0), "bytes_on_disk": int(st.get("bytes_on_disk") or 0)}
        b, v = out["baseline"], out["variant"]
        out["insert_time_ratio"] = round(v["insert_ms"] / b["insert_ms"], 3) if b["insert_ms"] else None
        out["written_bytes_ratio"] = round(v["written_bytes"] / b["written_bytes"], 3) if b["written_bytes"] else None
        out["storage_ratio"] = round(v["bytes_on_disk"] / b["bytes_on_disk"], 3) if b["bytes_on_disk"] else None
        out["parts_ratio"] = round(v["parts"] / b["parts"], 3) if b["parts"] else None
        out["thresholds"] = {"insert_cost_max_time_ratio": cfg["insert_cost_max_time_ratio"],
                             "insert_cost_max_storage_ratio": cfg["insert_cost_max_storage_ratio"]}
        out["within"] = within(out, cfg)
        return out
    except QueryError as e:
        return {"measured": False, "reason": "server_error", "error": str(e)[:300]}
    finally:
        for t in (var, base, src):
            try:
                sb.execute(f"DROP TABLE IF EXISTS {t} SYNC")
            except QueryError:
                pass


def _time_range(rec: dict) -> tuple[float, float] | None:
    """(lowest, highest) insert time ratio: the measured spread when there is one, else the one ratio."""
    r = rec.get("insert_time_ratio_range")
    if isinstance(r, (list, tuple)) and len(r) == 2 and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in r):
        return float(min(r)), float(max(r))
    t = rec.get("insert_time_ratio")
    return (float(t), float(t)) if isinstance(t, (int, float)) and not isinstance(t, bool) else None


def _others_within(rec: dict, cfg: dict) -> bool:
    s, w = rec.get("storage_ratio"), rec.get("wal_bytes_ratio")
    wal_cap = float(cfg.get("insert_cost_max_wal_ratio") or 0)
    return (s is None or s <= cfg["insert_cost_max_storage_ratio"]) and (not wal_cap or w is None or w <= wal_cap)


def within(rec: dict, cfg: dict) -> bool | None:
    """Whether a measured insert side stays within the thresholds; None when it was not measured. With a measured spread
    of the insert time (`insert_time_ratio_range`), within only when its highest round is."""
    if not rec or not rec.get("measured"):
        return None
    t = _time_range(rec)
    return (t is None or t[1] <= band(cfg)[0]) and _others_within(rec, cfg)


def band(cfg: dict) -> tuple[float, float]:
    """(lowest, highest) insert time ratio of the band around the limit (`insert_cost_band`): a spread that reaches
    into it is near the limit; under it, within; wholly over it, over."""
    limit = float(cfg["insert_cost_max_time_ratio"])
    b = max(float(cfg.get("insert_cost_band") or 0.0), 0.0)
    return limit / (1.0 + b), limit * (1.0 + b)


def near_limit(rec: dict, cfg: dict) -> bool:
    """The insert time limit lies inside the measured spread (the lowest round within it, the highest over it) and nothing
    else is over: a trade-off labelled "insert cost near the limit", never fixed and never flipping with the noise."""
    if not rec or not rec.get("measured"):
        return False
    t = _time_range(rec)
    low, high = band(cfg)
    return t is not None and t[1] > low and t[0] <= high and _others_within(rec, cfg)


def _median(xs: list[float]) -> float:
    ys = sorted(xs)
    m = len(ys) // 2
    return round(ys[m] if len(ys) % 2 else (ys[m - 1] + ys[m]) / 2, 3)


PG_INDEX = re.compile(r'^\s*CREATE\s+(UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(?:([\w"$]+)\s+)?ON\s+(?:ONLY\s+)?'
                      r'((?:"[^"]+"|[\w$]+)(?:\.(?:"[^"]+"|[\w$]+))?)', re.I)


def pg_variant_setup(setup_sql: list[str], table: str, target: str) -> list[str] | None:
    """The variant's CREATE INDEX statements on `table`, rewritten onto `target` (unnamed, so the server names them).
    ANALYZE, CREATE STATISTICS and CREATE EXTENSION are left out (nothing to replay on a copy). None when the setup holds
    anything else: it can not be replayed on an empty copy."""
    from .engines.pg_ddl import split_statements, unquote
    out = []
    for script in setup_sql or []:
        for stmt in split_statements(script):
            m = PG_INDEX.match(stmt)
            if not m:
                # statistics, and an extension the index needs (pg_trgm, btree_gin): the variant's own setup made it in
                # this database already, so the copies have it too
                if re.match(r"^\s*(ANALYZE|CREATE\s+STATISTICS|CREATE\s+EXTENSION)\b", stmt, re.I):
                    continue
                return None
            if unquote(m.group(3)).split(".")[-1].lower() != table.split(".")[-1].lower():
                return None
            out.append(f"CREATE {'UNIQUE ' if m.group(1) else ''}INDEX ON {target}" + stmt[m.end():])
    return out or None


def index_key(table: str, setup_sql: list[str], stats: dict, cfg: dict, existing: str = "") -> tuple | None:
    """What an insert-side measurement depends on: the table as loaded (its rows and size, and the indexes it has now,
    names left out: the copies are made LIKE it), the index statements as they are replayed on a copy (names left out) and
    the settings. Two variants (or a variant and an advisor suggestion) that add the same index to the same loaded table
    are measured once (`sb.insert_cost_cache`)."""
    plan = pg_variant_setup(setup_sql, table, "codecop_wc_target")
    if plan is None:
        return None
    return (table.replace('"', "").split(".")[-1].lower(), int(stats.get("rows") or 0), int(stats.get("bytes_on_disk") or 0), existing,
            tuple(sorted(" ".join(s.split()).lower() for s in plan)),
            tuple(sorted((k, v) for k, v in cfg.items() if k.startswith("insert"))))


def _existing_indexes(sb, q: str) -> str:
    """The table's indexes as definitions without their names, sorted: what a LIKE ... INCLUDING ALL copy carries."""
    return sb._psql(f"SELECT coalesce(string_agg(d, ';' ORDER BY d), '') FROM (SELECT regexp_replace(pg_get_indexdef(indexrelid), "
                    f"'^CREATE (UNIQUE )?INDEX \\S+ ON ', 'CREATE \\1INDEX ON ') AS d FROM pg_index WHERE indrelid = '{q}'::regclass) x;").strip()


def release_sources(sb) -> None:
    """Drop the staging copies of loaded rows the insert-side measurements share (after a load group)."""
    for src in list((getattr(sb, "_wc_sources", None) or {}).values()):
        try:
            sb.execute(f"DROP TABLE IF EXISTS {src[0]}")
        except QueryError:
            pass
    sb._wc_sources = {}
    sb.insert_cost_cache = {}


MARK = "codecop-wc-mark"


def _round_script(blocks: int, r: int, base: str, var: str, names: str, overriding: str, src: str, wal: bool) -> tuple[str, list[str]]:
    """One round of alternating batches as one psql session: per batch the WAL position, the EXPLAIN ANALYZE of the insert
    and the WAL position again, each after a marker. The timings are the server's own (EXPLAIN's Execution Time, the WAL
    position), so running them in one session changes nothing measured; it only saves a client round trip per statement."""
    lsn = "SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(), '0/0')::bigint;"
    lines, sides = [], []
    for k in range(blocks):
        # alternating which side goes first, per batch and per round, so that neither always meets a cold cache or a
        # fresh file extension
        order = (("base", base), ("var", var)) if (k + r) % 2 == 0 else (("var", var), ("base", base))
        for side, target in order:
            insert = f"INSERT INTO {target} ({names}){overriding} SELECT {names} FROM {src} WHERE codecop_n % {blocks} = {k}"
            lines += [f"\\echo {MARK}", lsn, f"\\echo {MARK}",
                      f"EXPLAIN (ANALYZE, {'WAL, ' if wal else ''}TIMING OFF, FORMAT JSON) {insert};", f"\\echo {MARK}", lsn]
            sides.append(side)
    return "\n".join(lines) + "\n", sides


def measure_postgres(sb, table: str, setup_sql: list[str], settings: dict | None) -> dict:
    """The insert side of an index on a PostgreSQL sandbox table: the same rows into a copy with and without it. The same
    index on the same loaded table is measured once per load group (`sb.insert_cost_cache`, record `same_index_as`);
    the staging copy of the rows is shared by every index of the table."""
    import copy as _copy
    import json as _json
    cfg = settings_of(settings)
    tag = uuid.uuid4().hex[:8]
    base, var = f"codecop_wc_base_{tag}", f"codecop_wc_var_{tag}"
    plan = pg_variant_setup(setup_sql, table, var)
    if plan is None:
        return {"measured": False, "reason": "setup_not_replayable"}
    q = sb._q(table)
    try:
        stats = sb.table_stats(table)
        rows = int(stats.get("rows") or 0)
        if rows <= 0:
            return {"measured": False, "reason": "table_empty"}
        key = index_key(table, setup_sql, stats, cfg, _existing_indexes(sb, q))
        cache = getattr(sb, "insert_cost_cache", None)
        if cache is None:
            cache = sb.insert_cost_cache = {}
        if key is not None and key in cache:
            # the same index on the same rows, measured a moment ago: the measurement is the same one, said so
            return {**_copy.deepcopy(cache[key]), "same_index_as": cache[key].get("measured_at") or "an earlier variant"}
        width = float(stats.get("heap_bytes") or 0) / rows if rows else 0.0
        n = max(min(rows, int(cfg["insert_rows"]), int(cfg["insert_sample_bytes"] / width) if width > 0 else rows), 1)
        cols = sb.rows(f"SELECT a.attname AS name, a.attidentity AS ident FROM pg_attribute a WHERE a.attrelid = '{q}'::regclass "
                       "AND a.attnum > 0 AND NOT a.attisdropped AND a.attgenerated = '' ORDER BY a.attnum")
        names = ", ".join('"' + c["name"].replace('"', '""') + '"' for c in cols)
        overriding = " OVERRIDING SYSTEM VALUE" if any(c.get("ident") == "a" for c in cols) else ""
        sources = getattr(sb, "_wc_sources", None)
        if sources is None:
            sources = sb._wc_sources = {}
        skey = (key[0] if key else table, rows, int(stats.get("bytes_on_disk") or 0), n)
        held = sources.get(skey[0])
        if held is not None and held[1] != skey:
            sb.execute(f"DROP TABLE IF EXISTS {held[0]}")       # the table was loaded again since: a new sample of its rows
            held = None
        if held is None:
            src = f"codecop_wc_src_{tag}"
            sb.execute(f"CREATE UNLOGGED TABLE {src} AS SELECT {names}, (row_number() OVER ()) - 1 AS codecop_n FROM {q} LIMIT {n}")
            # the first reader of fresh rows sets their hint bits and reads them from disk: done here, so neither side pays it
            # (the staging copy is only read whole: its visibility map does not matter, so no CHECKPOINT first; the comment
            # keeps the sandbox from adding one, engines/postgres.VACUUM_RE)
            sb.execute(f"/* staging */ VACUUM (ANALYZE) {src}")
            sources[skey[0]] = (src, skey)
        else:
            src = held[0]
        sb.execute(f"CREATE TABLE {base} (LIKE {q} INCLUDING ALL)")
        sb.execute(f"CREATE TABLE {var} (LIKE {q} INCLUDING ALL)")
        for stmt in plan:
            sb.execute(stmt)
        blocks = max(int(cfg["insert_blocks"]), 1)
        rounds = max(int(cfg["insert_rounds"]), 1)
        sides = {"base": {"ms": 0.0, "wal": 0, "wal_lsn": 0}, "var": {"ms": 0.0, "wal": 0, "wal_lsn": 0}}
        wal_option = True
        round_ms: list[tuple[float, float]] = []
        for r in range(rounds):
            if r:
                sb.execute(f"TRUNCATE {base}, {var}")       # the same rows again into empty copies: each round is a repeat
            ms = {"base": 0.0, "var": 0.0}
            script, order = _round_script(blocks, r, base, var, names, overriding, src, wal_option)
            try:
                text = sb._psql(script)
            except QueryError:
                if not wal_option or r:
                    raise
                wal_option = False          # a server before 13 has no WAL option: time and the LSN delta
                sb.execute(f"TRUNCATE {base}, {var}")
                script, order = _round_script(blocks, r, base, var, names, overriding, src, wal_option)
                text = sb._psql(script)
            parts = [x.strip() for x in text.split(MARK)[1:]]
            for i, side in enumerate(order):
                before, out, after = parts[3 * i], parts[3 * i + 1], parts[3 * i + 2]
                p = _json.loads(out)[0]
                ms[side] += float(p.get("Execution Time") or 0)
                sides[side]["ms"] += float(p.get("Execution Time") or 0)
                sides[side]["wal"] += int((p.get("Plan") or {}).get("WAL Bytes") or 0)
                sides[side]["wal_lsn"] += max(int(after or 0) - int(before or 0), 0)
            round_ms.append((ms["base"], ms["var"]))
        sizes = sb.rows(f"SELECT pg_total_relation_size('{base}'::regclass) AS base, pg_total_relation_size('{var}'::regclass) AS var, "
                        f"pg_indexes_size('{var}'::regclass) - pg_indexes_size('{base}'::regclass) AS index_bytes")[0]
        out = {"measured": True, "engine": "postgres", "rows": n, "blocks": blocks, "rounds": rounds,
               "basis": "the same rows inserted into two empty copies of the table, one with the index, in alternating batches, "
                        "repeated per round"}
        for side, label, size in (("base", "baseline", int(sizes["base"])), ("var", "variant", int(sizes["var"]))):
            wal = sides[side]["wal"] if sides[side]["wal"] else sides[side]["wal_lsn"]
            out[label] = {"insert_ms": round(sides[side]["ms"], 2), "wal_bytes": wal, "bytes_on_disk": size}
        out["wal_from"] = "explain_wal" if sides["base"]["wal"] else "wal_lsn_delta"
        b, v = out["baseline"], out["variant"]
        out["index_bytes"] = int(sizes["index_bytes"] or 0)
        ratios = [round(vm / bm, 3) for bm, vm in round_ms if bm]
        out["insert_time_ratios"] = ratios
        out["insert_time_ratio"] = _median(ratios) if ratios else None
        out["insert_time_ratio_range"] = [min(ratios), max(ratios)] if ratios else None
        out["wal_bytes_ratio"] = round(v["wal_bytes"] / b["wal_bytes"], 3) if b["wal_bytes"] else None
        out["storage_ratio"] = round(v["bytes_on_disk"] / b["bytes_on_disk"], 3) if b["bytes_on_disk"] else None
        out["thresholds"] = {"insert_cost_max_time_ratio": cfg["insert_cost_max_time_ratio"],
                             "insert_cost_max_storage_ratio": cfg["insert_cost_max_storage_ratio"],
                             "insert_cost_max_wal_ratio": cfg["insert_cost_max_wal_ratio"]}
        out["within"] = within(out, cfg)
        out["near_limit"] = near_limit(out, cfg)
        out["measured_at"] = time.strftime("%H:%M:%S")
        if key is not None:
            cache[key] = _copy.deepcopy(out)
        return out
    except (QueryError, ValueError, KeyError, IndexError) as e:
        return {"measured": False, "reason": "server_error", "error": str(e)[:300]}
    finally:
        for t in (var, base):
            try:
                sb.execute(f"DROP TABLE IF EXISTS {t}")
            except QueryError:
                pass


def measure_findings(sb, rank: dict, findings: list[dict], settings: dict | None, log=lambda msg: None) -> int:
    """Measure the insert side of every table-level variant that read less (verdict win or mixed) in `findings` (one
    scale's bench records), in place: `insert_cost` on the variant's record. Returns how many were measured."""
    cfg = settings_of(settings)
    engine = getattr(sb, "engine", "")
    if not cfg["insert_cost"] or engine not in ("clickhouse", "postgres"):
        return 0
    cands = {c["finding"]: c for c in rank.get("candidates") or []}
    done = 0
    started = time.monotonic()
    for f in findings:
        c = cands.get(f.get("finding"))
        if c is None or not (f.get("baseline") or {}).get("ok"):
            continue
        for rec in f.get("variants") or []:
            i = rec.get("index", 0)
            v = c["variants"][i] if i < len(c.get("variants") or []) else {}
            if not table_level(v, engine) or rec.get("verdict") not in ("win", "mixed"):
                continue
            table = next((t for t in c.get("tables") or [] if any(re.search(rf"\b{re.escape(_bare(t))}\b", s) for s in v.get("setup_sql") or [])), None)
            if table is None:
                rec["insert_cost"] = {"measured": False, "reason": "table_not_found_in_setup"}
                continue
            rec["insert_cost"] = measure(sb, table, v.get("setup_sql") or [], cfg, log)
            done += rec["insert_cost"].get("measured", False)
            ic = rec["insert_cost"]
            if ic.get("measured"):
                log(f"{f['finding']} variant {i + 1} ({v['kind']}): insert side x{ic.get('insert_time_ratio')} time, "
                    f"x{ic.get('storage_ratio')} storage over {ic['rows']:,} rows in {ic['blocks']} inserts")
            else:
                log(f"{f['finding']} variant {i + 1} ({v['kind']}): insert side not measured ({ic.get('reason')})")
    if done:
        log(f"insert side of {done} table-level variant(s) measured in {time.monotonic() - started:.0f}s")
    return done
