"""`codecop apply --check`: run a plan end to end on the sandbox and say what happened.

Only ever a sandbox container this process started (engines/): never a database from an env file.

For each plan the finding's tables are rebuilt and loaded as the benchmark loaded them, then the plan's own
statements run in order. A plan passes when every step ran, every verification query came back as the plan
says it must, the benchmarked query reads what the benchmark measured for the variant (within a tolerance,
because merges are not deterministic) with the same result, and the rollback did what it says.

A re-key is also exercised the way production would: rows are inserted into the table while the migration
is in flight (after the forwarding view exists, after the backfill, after the swap), a view on the table
counts every insert it sees, and the swap is undone and redone before the old copy is dropped.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone

from .. import __version__, engines
from ..engines.base import QueryError, SandboxError
from .common import short
from .html import fingerprint

TOLERANCE = 1.25            # the migrated table may read this much more than the benchmark's variant did
SLACK = {"clickhouse": 16384, "postgres": 100}      # ...or this many rows more (two granules; a few heap pages), whichever is larger
LIVE_ROWS = 1000


def evaluate(results: list[list[dict]], expect: dict | None) -> tuple[bool, str]:
    """Does a read step's result look the way the plan says? `expect` is the plan's small vocabulary:
    statement (which statement's rows, default the last), min_rows, max_rows, every {column: value}, every_in {column: [values]}."""
    if not expect or "measure" in expect:
        return True, ""
    rows = results[expect.get("statement", len(results) - 1)] if results else []
    if "min_rows" in expect and len(rows) < expect["min_rows"]:
        return False, f"{len(rows)} rows, expected at least {expect['min_rows']}"
    if "max_rows" in expect and len(rows) > expect["max_rows"]:
        return False, f"{len(rows)} rows, expected at most {expect['max_rows']}"
    for column, value in (expect.get("every") or {}).items():
        bad = [r for r in rows if _norm(r.get(column)) != _norm(value)]
        if bad:
            return False, f"{len(bad)} of {len(rows)} rows have {column} != {value}"
    for column, values in (expect.get("every_in") or {}).items():
        bad = [r.get(column) for r in rows if r.get(column) not in values]
        if bad or not rows:
            return False, f"{column} is {bad[0] if bad else 'missing'}, expected one of {', '.join(map(str, values))}"
    return True, f"{len(rows)} row{'s' if len(rows) != 1 else ''} as expected"


def _norm(value):
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value).lower() if isinstance(value, str) and value.lower() in ("true", "false") else str(value)


class Runner:
    """Runs one plan's statements on a sandbox, adapting only what a single-node sandbox forces."""

    def __init__(self, sb, engine: str):
        self.sb, self.engine = sb, engine

    def change(self, sql: str, settings: dict | None = None) -> None:
        if self.engine == "clickhouse":
            from ..engines.clickhouse import plain_engine
            if re.match(r"\s*CREATE\s+TABLE", sql, re.I):
                sql = plain_engine(sql)          # Replicated*/Shared* need a cluster; the sandbox is one server
            self.sb.execute(sql, settings=settings or None)
        else:
            self.sb.execute(sql)

    def read(self, sql: str) -> list[dict]:
        return self.sb.rows(sql)

    def scalar(self, sql: str):
        rows = self.read(sql)
        return next(iter(rows[0].values())) if rows else None


def _measure(sb, sql: str, params: dict) -> dict:
    m = sb.measure(sql, params, 1)
    return {"ok": m.ok, "error": m.error[:300], "read_rows": m.read_rows, "read_bytes": m.read_bytes, "result_rows": m.result_rows,
            "result_hash": m.result_hash}


def _compare(engine: str, expected: dict, before: dict, after: dict, reference_hash: str, same_results: bool) -> dict:
    out = {"before": {k: before.get(k) for k in ("read_rows", "read_bytes", "result_rows")},
           "after": {k: after.get(k) for k in ("read_rows", "read_bytes", "result_rows")},
           "bench": {k: expected.get(k) for k in ("read_rows", "read_bytes", "baseline_read_rows", "table_rows")} if expected.get("read_rows") is not None else None,
           "ok": False, "detail": ""}
    if not after["ok"]:
        out["detail"] = "the query failed: " + after["error"][:200]
        return out
    if out["bench"]:
        limit = max(expected["read_rows"] * TOLERANCE, expected["read_rows"] + SLACK.get(engine, 100))
        reads_ok = after["read_rows"] <= limit
        out["limit_rows"] = int(limit)
        word = f"reads {after['read_rows']:,} rows; the benchmark measured {expected['read_rows']:,} for this variant"
    else:
        reads_ok = before["ok"] and after["read_rows"] <= before["read_rows"] * 0.8
        word = f"reads {after['read_rows']:,} rows, {before.get('read_rows', 0):,} before"
    results_ok = (not same_results) or not reference_hash or after["result_hash"] == reference_hash
    out["same_results"] = None if not same_results or not reference_hash else results_ok
    out["ok"] = reads_ok and results_ok
    out["detail"] = word + ("" if results_ok else "; the result differs from before the migration")
    return out


def _live_column(sb, table: str, key: list[str], partition_by: str) -> tuple[str, str] | None:
    """A sorting-key column whose value can be changed to make rows that are new, without moving them to another partition."""
    types = sb.column_types(table)
    for part in key:
        name = part.strip("`")
        typ = types.get(name, "")
        if name not in types or re.search(rf"\b{re.escape(name)}\b", partition_by or ""):
            continue
        if re.fullmatch(r"(?:LowCardinality\()?String\)?", typ):
            return name, f"concat({name}, '~codecop-live-{{n}}')"
        if re.fullmatch(r"U?Int64", typ):
            return name, f"{name} + 1000000007 * {{n}}"
    return None


def _check_rekey(run: Runner, plan: dict, finding: dict, result: dict, log) -> None:
    """A re-key, with writes arriving while it runs. Fills result["steps"], ["probes"], ["measure"], ["rollback"]."""
    sb = run.sb
    table, new_table = plan["table"], plan["new_table"]
    final = " FINAL" if any("FINAL" in s for st in plan["steps"] if st["id"] == "verify_counts" for s in st["sql"]) else ""
    count = lambda t: int(run.scalar(f"SELECT count() AS n FROM {t}{final}"))                       # noqa: E731
    key_of = lambda t: run.scalar(f"SELECT sorting_key FROM system.tables WHERE database = currentDatabase() AND name = '{short(t)}'")   # noqa: E731
    squash = lambda text: re.sub(r"\s+", "", str(text or ""))        # noqa: E731
    probes = result["probes"]
    steps = {s["id"]: s for s in plan["steps"]}
    old_key_text, start_rows = key_of(table), count(table)
    partition_by = run.scalar(f"SELECT partition_key FROM system.tables WHERE database = currentDatabase() AND name = '{short(table)}'") or ""
    live = _live_column(sb, table, plan["old_key"], partition_by)
    probe_view, probe_table = f"{table}__codecop_probe_mv", f"{table}__codecop_probe"
    run.change(f"CREATE TABLE {probe_table} (k UInt8, n UInt64) ENGINE = SummingMergeTree ORDER BY k")
    run.change(f"CREATE MATERIALIZED VIEW {probe_view} TO {probe_table} AS SELECT 1 AS k, count() AS n FROM {table}")
    written = 0

    def write_live(n: int, label: str) -> None:
        """Insert rows into the table the application writes to, as production would while the migration runs."""
        nonlocal written
        if not live:
            probes.append({"id": f"live_{n}", "label": label, "ok": None, "detail": "skipped: no key column this probe can vary"})
            return
        before = count(table)
        # new rows land where production's would: in the newest partition
        newest = run.scalar(f"SELECT max(partition_id) AS p FROM system.parts WHERE active AND database = currentDatabase() AND table = '{short(table)}'")
        run.change(f"INSERT INTO {table} SELECT * REPLACE ({live[1].format(n=n)} AS {live[0]}) FROM {table} WHERE _partition_id = '{newest}' LIMIT {LIVE_ROWS}")
        added = count(table) - before
        written += added
        probes.append({"id": f"live_{n}", "label": label, "ok": added == LIVE_ROWS, "detail": f"{added:,} new rows written to {short(table)}"})

    def verify(label: str, pid: str) -> None:
        ok, detail = evaluate([run.read(steps["verify_checksums"]["sql"][0])], steps["verify_checksums"]["expect"])
        probes.append({"id": pid, "label": label, "ok": ok, "detail": "row counts and checksums equal in every partition" if ok else detail})

    reference = {"hash": ""}

    def after(step_id: str) -> None:
        if step_id == "catch_up" and plan.get("collapses_duplicates"):
            write_live(1, "Writes after the forwarding view, before the backfill")
        elif step_id == "catch_up":
            # the plan itself asks for a write pause while a partition is copied: a row written now would be copied twice
            probes.append({"id": "live_1", "label": "Writes during the backfill", "ok": None,
                           "detail": "not tried: this engine keeps duplicates, and the plan asks for a write pause while a partition is copied"})
        elif step_id == "backfill":
            write_live(2, "Writes after the backfill")
        elif step_id == "verify_checksums":
            reference["hash"] = _measure(sb, finding["baseline_sql"], finding.get("params") or {})["result_hash"]
        elif step_id == "swap":
            now = key_of(table)
            probes.append({"id": "key_after_swap", "label": "The table has the new key", "ok": squash(now) != squash(old_key_text) and squash(now) == key_of_plan,
                           "detail": f"ORDER BY ({now})"})
        elif step_id == "confirm":
            write_live(3, "Writes after the swap")
            verify("Old-key copy still current after the swap", "old_copy_current")
            seen = int(run.scalar(f"SELECT sum(n) AS n FROM {probe_table}") or 0)
            probes.append({"id": "views_follow", "label": "A view on the table saw every insert once", "ok": seen == written,
                           "detail": f"{seen:,} rows seen by the view, {written:,} written"})

    def before(step_id: str) -> None:
        if step_id == "cleanup":
            # the rollback drill: undo the swap, look, then redo it so the cleanup step runs on the swapped state
            undo = next(r for r in plan["rollback"] if r["when"].startswith("after the swap"))
            for sql in undo["sql"]:
                run.change(sql)
            back, rows = key_of(table), count(table)
            ok = squash(back) == squash(old_key_text) and rows == start_rows + written
            verify("Both copies equal after undoing the swap", "rollback_equal")
            result["rollback"] = {"ok": ok and probes[-1]["ok"], "detail": f"swap undone: ORDER BY ({back}), {rows:,} rows, none lost"
                                  if ok else f"after undoing the swap: ORDER BY ({back}), {rows:,} rows, expected {start_rows + written:,}"}
            for sql in steps["swap"]["sql"]:
                run.change(sql)
            run.change(f"DROP VIEW IF EXISTS {probe_view}")
            run.change(f"DROP TABLE IF EXISTS {probe_table}")

    key_of_plan = squash(", ".join(plan["new_key"]))
    _run_steps(run, plan, finding, result, log, after=after, before=before, reference=reference)
    if result["steps"] and result["steps"][-1]["id"] == "cleanup" and result["steps"][-1]["ok"]:
        left = int(run.scalar(f"SELECT count() AS n FROM system.tables WHERE database = currentDatabase() AND name IN ('{short(new_table)}', '{short(new_table)}_feed')"))
        rows = count(table)
        probes.append({"id": "end_state", "label": "End state", "ok": left == 0 and rows == start_rows + written and squash(key_of(table)) == key_of_plan,
                       "detail": f"{short(table)}: ORDER BY ({key_of(table)}), {rows:,} rows; the copy and the view are gone"})


def _run_steps(run: Runner, plan: dict, finding: dict, result: dict, log, *, after=lambda step_id: None, before=lambda step_id: None,
               reference: dict | None = None) -> None:
    sb = run.sb
    params = finding.get("params") or {}
    variant_same = plan.get("same_results", True)
    first = _measure(sb, finding["baseline_sql"], params)
    result["baseline"] = {k: first.get(k) for k in ("ok", "read_rows", "read_bytes", "result_rows")}
    reference = reference if reference is not None else {"hash": first["result_hash"]}
    failed = False
    for s in plan["steps"]:
        rec = {"n": s["n"], "id": s["id"], "ok": False, "ms": 0.0, "detail": "", "statements": 0}
        result["steps"].append(rec)
        if failed:
            rec["detail"] = "not run: an earlier step failed"
            rec["skipped"] = True
            continue
        started = time.monotonic()
        try:
            before(s["id"])
            measure = (s.get("expect") or {}).get("measure")
            if measure:
                got = _measure(sb, measure["sql"], measure.get("params") or params)
                result["measure"] = _compare(run.engine, measure, first, got, reference["hash"], variant_same)
                rec.update(ok=result["measure"]["ok"], detail=result["measure"]["detail"], statements=1)
            else:
                results = []
                for sql in s["sql"]:
                    if s["effect"] == "read":
                        results.append(run.read(sql))
                    else:
                        run.change(sql, s.get("sandbox_settings"))
                    rec["statements"] += 1
                pp = s.get("per_partition")
                if pp:
                    ids = [str(r["partition_id"]) for r in run.read(pp["list_sql"])]
                    ids = ids[-1:] if pp.get("scope") == "newest" else ids
                    for pid in ids:
                        run.change(pp["template"].replace("{partition_id}", pid), s.get("sandbox_settings"))
                    rec["statements"] += len(ids)
                    rec["detail"] = "ran for the newest sandbox partition" if pp.get("scope") == "newest" else f"ran once per sandbox partition ({len(ids)})"
                ok, detail = evaluate(results, s.get("expect"))
                rec.update(ok=ok, detail=detail or rec["detail"])
            if rec["ok"]:
                after(s["id"])
        except QueryError as e:
            rec.update(ok=False, detail=str(e)[:300])
        rec["ms"] = round((time.monotonic() - started) * 1000, 1)
        log(f"{plan['finding']} step {s['n']} {s['id']}: {'ok' if rec['ok'] else 'FAILED'} {rec['detail'][:120]}")
        failed = failed or not rec["ok"]


def _exists_sql(engine: str, plan: dict) -> list[tuple[str, str]]:
    """Queries that return 0 when what the plan built is gone, for the rollback drill."""
    out = []
    if engine == "postgres":
        for name in plan.get("indexes") or []:
            out.append((name, f"SELECT count(*) AS n FROM pg_class WHERE oid = to_regclass('{name}')"))
    else:
        for s in plan["steps"]:
            m = re.match(r"\s*ALTER\s+TABLE\s+([`\"\w.]+)\s+ADD\s+(PROJECTION|INDEX)\s+(?:IF\s+NOT\s+EXISTS\s+)?([`\"\w]+)", (s["sql"] or [""])[0], re.I)
            if m:
                system = "projections" if m.group(2).upper() == "PROJECTION" else "data_skipping_indices"
                out.append((m.group(3), f"SELECT count() AS n FROM system.{system} WHERE database = currentDatabase() AND table = '{short(m.group(1))}' "
                                        f"AND name = '{short(m.group(3))}'"))
    return out


def _check_simple(run: Runner, plan: dict, finding: dict, result: dict, log) -> None:
    """An index, a projection, or statements run as written: the steps, then the rollback, then a look that it is gone."""
    _run_steps(run, plan, finding, result, log)
    if not all(s["ok"] for s in result["steps"]):
        return
    undo = next((r for r in plan["rollback"] if r["possible"] and r["sql"]), None)
    if not undo:
        return
    try:
        for sql in undo["sql"]:
            run.change(sql, {"mutations_sync": 2} if run.engine == "clickhouse" else None)
        left = [(name, int(run.scalar(sql) or 0)) for name, sql in _exists_sql(run.engine, plan)]
        still = [name for name, n in left if n]
        result["rollback"] = {"ok": not still, "detail": (f"{', '.join(n for n, _ in left)} dropped" if left else "rollback statements ran")
                              if not still else f"still there after the rollback: {', '.join(still)}"}
    except QueryError as e:
        result["rollback"] = {"ok": False, "detail": str(e)[:300]}


def run(findings: dict, plans: list[dict], *, bench: dict | None = None, engine_version: str | None = None, runtime: str | None = None,
        log=lambda msg: None) -> dict:
    """Validate every plan with steps on one sandbox. Returns check.json's content."""
    from .. import bench as bench_mod

    engine_name = findings["engine"]
    engine = engines.get(engine_name)
    version = engine_version or findings.get("engine_version") or ""
    out = {"schema_version": 1, "tool_version": __version__, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "engine": engine_name, "engine_version": version, "where": "local sandbox container", "tolerance": TOLERANCE, "results": []}
    # an advisor plan (advisor.json) has no finding to rebuild the sandbox from: `codecop bench` built and measured it already
    todo = [p for p in plans if p.get("steps") and p["finding"] in {f["finding"] for f in findings["findings"]}]
    if not todo:
        return out
    max_rows = (bench or {}).get("max_rows") or max((t.get("target_rows") or 0 for t in findings.get("sandbox_tables") or []), default=2_000_000)
    fraction = ((bench or {}).get("scales") or [{}])[-1].get("fraction") or 1.0
    profile = {"tables": findings.get("profile") or []}
    by_id = {f["finding"]: f for f in findings["findings"]}
    with engine.sandbox(version, runtime=runtime) as sb:
        out["server_version"], out["runtime"] = sb.server_version(), sb.runtime
        runner = Runner(sb, engine_name)
        for plan in todo:
            finding = by_id[plan["finding"]]
            result = {"finding": plan["finding"], "recipe": plan["recipe"], "fingerprint": fingerprint(plan), "ok": False, "steps": [], "probes": [], "measure": None, "rollback": None,
                      "tables": [], "error": ""}
            out["results"].append(result)
            started = time.monotonic()
            try:
                definitions = [d for d in findings.get("table_definitions") or [] if d["name"] in finding["tables"]]
                loaded = bench_mod.load_tables(sb, {"table_definitions": definitions, "candidates": [finding]}, profile, max_rows, fraction, log)
                result["tables"] = [{"name": t["name"], "rows": t.get("rows", 0), "ok": t["ok"], "error": t.get("error", "")[:200]} for t in loaded]
                if not all(t["ok"] for t in loaded):
                    result["error"] = "a table could not be built on the sandbox"
                    continue
                (_check_rekey if plan["recipe"] == "rekey" else _check_simple)(runner, plan, finding, result, log)
            except (QueryError, SandboxError) as e:
                result["error"] = str(e)[:400]
                if isinstance(e, SandboxError):
                    try:
                        sb.revive()
                    except SandboxError:
                        break
            finally:
                result["duration_s"] = round(time.monotonic() - started, 1)
            result["ok"] = (not result["error"] and bool(result["steps"]) and all(s["ok"] for s in result["steps"])
                            and all(p["ok"] is not False for p in result["probes"]) and (result["measure"] or {}).get("ok", False)
                            and (result["rollback"] or {"ok": True})["ok"])
    out["ok"] = bool(out["results"]) and all(r["ok"] for r in out["results"])
    return out
