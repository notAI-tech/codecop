"""The sandbox proof of advisor.json: each proposed index built for real, every statement it claims measured before and
after it, as a set.

Called by `codecop bench` (bench.run's `after_scale` hook) at the largest scale, while the table's data is loaded, after the
ranked candidates were measured:

  1. Runnable forms. A statement the advisor read is run as the benchmark already runs it when it is a candidate
     (ranked, observed or built for a scenario: its baseline and parameters). Otherwise, a statement from code whose
     text has no part known only at run time and whose every placeholder is compared with a column is bound here: each
     value is the column's value in the sandbox table's middle row (generated data, never a real value), LIMIT 100 and
     OFFSET 0. Anything else is listed as claimed, not measured, and never counts towards a verified gain.
  2. Before and after. Every runnable statement the index serves, and up to `max_measured_per_suggestion` statements of
     the same table it does not serve (did they get worse? a plan can change for them too), measured without the
     index and with it, EXPLAIN (ANALYZE, BUFFERS) as for any variant. Pages decide (bench.verdict, pages_decide); the
     same rows are shown by the result hash with the single-statement rules (bench.Comparison: ties under ORDER BY ...
     LIMIT are compared before the LIMIT; the text is the baseline's and the setup only adds an access path, so a plan
     whose rows differ is "not compared", never "differs").
  3. Write side. The same rows inserted into a copy of the table with and without the index (writecost.measure_postgres):
     time, WAL bytes and size; blockers.insert_cost_rule decides as for any table-level variant.
  4. Visibility map. Right after the load the table is VACUUMed, so every heap page is all-visible and an index-only
     scan never visits the heap: that is a production table just vacuumed, not a table being written to. When a
     statement's plan with the index is an Index Only Scan on it, the statement is measured a second time after
     `vm_touch_share` of the table's heap pages were rewritten without VACUUM (`UPDATE ... SET c = c` on a page sample,
     then ANALYZE), with and without the index. The verdict uses that second run (`honest_verdict`); both are reported.
     The table is VACUUMed again afterwards.
"""

from __future__ import annotations

import re
import time

from . import advisor as A
from . import bench as bench_mod
from . import nomatch
from .engines.base import Measurement, QueryError, SandboxError, outside_quotes

# finding -> the suggestions measured on it in this process: {id, name, table, ddl, verdict, reason} (the large-tenant
# curve measures them again for its tenant, tenantcurve.py)
SERVED: dict[str, list[dict]] = {}

MEASURED_KEYS = ("ok", "error", "read_rows", "read_bytes", "result_rows", "duration_ms", "shared_hit_blocks", "shared_read_blocks", "node_types",
                 "keys_examined")


def _numbers(m: Measurement | None) -> dict | None:
    if m is None:
        return None
    d = m.to_dict()
    out = {k: d.get(k) for k in MEASURED_KEYS if k in d}
    out["pages"] = int((d.get("read_bytes") or 0) // max(int(d.get("block_size") or d.get("page_size") or 8192), 1))
    out["error"] = (out.get("error") or "")[:300]
    return out


def candidate_maps(rank: dict | None) -> tuple[dict, dict]:
    by_site, by_hash = {}, {}
    for c in (rank or {}).get("candidates") or []:
        if not c.get("baseline_sql") or isinstance(c.get("write"), dict):
            continue        # a write statement is measured by writebench only, inside a rolled-back transaction
        h = (c.get("observed") or {}).get("hash")
        if h:
            by_hash.setdefault(str(h), c)
        if c.get("sql_from") != "query_log" and c.get("id"):
            by_site.setdefault(c["id"], c)
    return by_site, by_hash


def _literal(v: str, op: str) -> str:
    if op == "any":
        v = "{" + '"' + str(v).replace("\\", "\\\\").replace('"', '\\"') + '"' + "}"
    return "'" + str(v).replace("'", "''") + "'"


def bind(sb, info: dict, loaded: set[str], cache: dict) -> tuple[dict | None, str]:
    """A runnable form of a statement from code: (runnable, '') or (None, why not)."""
    if info.get("runtime_parts"):
        return None, "runtime_parts"
    if info.get("unbound"):
        return None, "parameter_not_bound_to_a_column"
    if info.get("positional", 0) > 1:
        return None, "positional_parameters"
    if not set(info.get("tables") or []) <= loaded:
        return None, "table_not_loaded"
    values: dict[str, str] = {}
    for p, (table, col, op) in (info.get("binds") or {}).items():
        if op == "limit":
            values[p] = "100"
            continue
        if op == "offset":
            values[p] = "0"
            continue
        key = (table, col)
        if key not in cache:
            try:
                q = sb._q(table)
                n = int(sb.table_stats(table).get("rows") or 0)
                got = sb.rows(f'SELECT ("{col}")::text AS v FROM {q} WHERE "{col}" IS NOT NULL OFFSET {max(n // 2, 0)} LIMIT 1')
                cache[key] = got[0]["v"] if got else None
            except QueryError:
                cache[key] = None
        if cache[key] is None:
            return None, "no_value_in_sandbox"
        values[p] = cache[key] if op in ("limit", "offset") else _literal(cache[key], op)
    text = info["text"]
    sql, _ = A.prepare_sql(text)

    def change(part: str) -> str:
        for p, v in sorted(values.items(), key=lambda kv: -len(kv[0])):
            if p.startswith("$"):
                part = re.sub(re.escape(p) + r"(?!\d)", v, part)
            elif p.startswith(":"):
                part = re.sub(r"(?<![:\w])" + re.escape(p) + r"\b", v, part)
            elif p == "?":
                part = re.sub(r"(?<![\w?])\?(?![\w?|&-])", v, part)
        return part
    return {"sql": outside_quotes(sql, change), "params": {}, "how": "bound_here",
            "values_from": "the sandbox table's middle row (generated data); LIMIT 100, OFFSET 0"}, ""


def runnable_of(sb, info: dict, by_site: dict, by_hash: dict, profile: dict, loaded: set[str], cache: dict, allow_bind: bool) -> tuple[dict | None, str]:
    from . import fidelity
    c = by_hash.get(str(info.get("hash"))) if info.get("hash") else None
    c = c or next((by_site[s] for s in info.get("site_ids") or [] if s in by_site), None)
    if c is not None:
        if not {A.short(t) for t in c.get("tables") or []} <= loaded:
            return None, "table_not_loaded"
        return {"sql": c["baseline_sql"], "params": fidelity.params_of(c, profile or {}), "how": "candidate", "finding": c["finding"],
                "param_ops": c.get("param_ops") or {}}, ""
    if not allow_bind:
        return None, "not_a_candidate"
    return bind(sb, info, loaded, cache)


def _index_only(m: Measurement | None, name: str) -> bool:
    return bool(m and m.ok and any(s.get("node") == "Index Only Scan" and A.short(s.get("index")) == name.lower() for s in getattr(m, "scans", []) or []))


def _uses(m: Measurement | None, name: str) -> bool:
    return bool(m and m.ok and (any(A.short(s.get("index")) == name.lower() for s in getattr(m, "scans", []) or [])
                                or name.lower() in (m.explain or "").lower()))


def _verdict(sb, base: Measurement, m: Measurement, match, compared: str, rows_only: bool) -> tuple[str, str]:
    why = compared.removeprefix("not compared: ") if match is None else ""
    return bench_mod.verdict(base, m, True, rows_only, sb.floor_bytes, sb.floor_rows, match=match, why=why, pages_decide=True)


def touch(sb, table: str, share: float) -> dict:
    """Rewrite the rows of `share` of the table's heap pages without VACUUM: their pages are no longer all-visible."""
    q = sb._q(table)
    cols = sb.rows(f"SELECT a.attname AS name FROM pg_attribute a WHERE a.attrelid = '{q}'::regclass AND a.attnum > 0 AND NOT a.attisdropped "
                   "AND a.attgenerated = '' AND a.attidentity = '' AND NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = a.attrelid "
                   "AND a.attnum = ANY(i.indkey)) ORDER BY a.attnum LIMIT 1")
    if not cols:
        cols = sb.rows(f"SELECT a.attname AS name FROM pg_attribute a WHERE a.attrelid = '{q}'::regclass AND a.attnum > 0 AND NOT a.attisdropped "
                       "AND a.attgenerated = '' AND a.attidentity = '' ORDER BY a.attnum LIMIT 1")
    if not cols:
        return {"touched": False, "reason": "no_column_to_rewrite"}
    c = '"' + cols[0]["name"].replace('"', '""') + '"'
    pct = max(min(share * 100.0, 100.0), 0.0)
    for name in list((getattr(sb, "loaded", None) or {})):
        if A.short(name) == A.short(table):
            from . import testdata
            testdata.preserve(sb, name, sb.loaded)  # saved test data: the table as loaded is kept aside, a copy is rewritten
            sb.loaded.pop(name, None)       # rewritten rows: a later bench of the run loads it again (bench.load_tables)
    sb.execute(f"UPDATE {q} SET {c} = {c} WHERE ctid = ANY(ARRAY(SELECT ctid FROM {q} TABLESAMPLE SYSTEM ({pct:g}) REPEATABLE (7)))")
    sb.execute(f"ANALYZE {q}")
    vm = sb.rows(f"SELECT relpages AS pages, relallvisible AS all_visible FROM pg_class WHERE oid = '{q}'::regclass")[0]
    pages = int(vm.get("pages") or 0)
    return {"touched": True, "share_setting": share, "pages": pages, "all_visible_pages": int(vm.get("all_visible") or 0),
            "all_visible_share": round(int(vm.get("all_visible") or 0) / pages, 4) if pages else None, "column_rewritten": cols[0]["name"]}


def plan_shapes(sb, forms: list[dict]) -> list[str | None]:
    """The plan each runnable form gets now, without running it (EXPLAIN (COSTS OFF), one psql call for all): a stable
    text per form, None when it could not be planned. Two equal shapes are one plan: the same pages and rows are read."""
    if forms and getattr(sb, "engine", "") in ("sqlite", "mongodb"):
        from .advisor_mongo import plan_shape as mongo_shape
        from .advisor_sqlite import plan_shape
        return [(mongo_shape if sb.engine == "mongodb" else plan_shape)(sb, f) for f in forms]
    if not forms or not hasattr(sb, "_psql") or getattr(sb, "engine", "") != "postgres":
        return [None] * len(forms)
    from .engines.postgres import MARK, render_params
    import json as _json
    script = sb.SESSION + "".join(f"\\echo {MARK}\nEXPLAIN (COSTS OFF, FORMAT JSON) "
                                  f"{sb.frozen(render_params(f['sql'].strip().rstrip(';'), f['params']))};\n" for f in forms)
    try:
        chunks = [c.strip() for c in sb._psql(script).split(MARK)[1:]]
        got = [_json.dumps(_json.loads(c)[0]["Plan"], sort_keys=True) for c in chunks]
    except (QueryError, ValueError, KeyError, IndexError, TypeError):
        return [None] * len(forms)
    return got if len(got) == len(forms) else [None] * len(forms)


def run_table(sb, table: str, suggestions: list[dict], doc: dict, by_site: dict, by_hash: dict, profile: dict, loaded: set[str], runs: int,
              cfg: dict, insert_settings: dict | None, log, growth_left: list[int] | None = None, gate=None) -> dict[str, dict]:
    """Every suggestion on one loaded table: {suggestion id: record}. `growth_left`: how many suggestions of the run may
    still be measured again on a larger table (advisor_growth.py). `gate(sb, table, s, {served: baseline})`: why a
    suggestion is not built after all ('' to build it; advisor_sqlite.gate)."""
    from . import writecost
    infos = {i["ref"]: i for i in doc.get("statements") or []}
    trow = next((t for t in doc.get("tables") or [] if A.short(t["table"]) == table), {})
    cache: dict = {}
    forms: dict[str, tuple[dict | None, str]] = {}
    bases: dict[str, Measurement] = {}
    compares: dict[str, bench_mod.Comparison] = {}
    misses: dict[str, dict] = {}        # statement -> its run where nothing matches, when that reads more (nomatch.worse_run)
    out: dict[str, dict] = {}

    def form(ref: str) -> tuple[dict | None, str]:
        if ref not in forms:
            info = infos.get(ref)
            forms[ref] = runnable_of(sb, info, by_site, by_hash, profile, loaded, cache, cfg["bind_code_statements"]) if info else (None, "unknown")
        return forms[ref]

    def baseline(ref: str) -> Measurement | None:
        f, _ = form(ref)
        if f is None:
            return None
        if ref not in bases:
            bases[ref] = sb.measure(f["sql"], f["params"], runs)
            if bases[ref].ok and bases[ref].result_rows == 0 and f["params"]:
                # the drawn values meet on no row: values from one row it returns, so the index's sameness can be shown
                from . import matchrow
                mp = matchrow.matched(sb, f["sql"], f["params"])
                m = sb.measure(f["sql"], mp, runs) if mp else None
                if m is not None and m.ok and m.result_rows > 0:
                    f["params"], bases[ref] = mp, m
                    f["values_from"] = "one row the statement returns (generated data)"
            compares[ref] = bench_mod.Comparison(sb, {"baseline_sql": f["sql"]}, bases[ref], f["params"])
            # a lookup that stopped at an early seeded row: also measured where nothing matches (nomatch.py)
            miss = nomatch.worse_run(sb, f["sql"], f["params"], f.get("param_ops") or {}, bases[ref], runs)
            if miss:
                misses[ref] = miss
        return bases[ref]

    base_shapes: dict[str, str | None] = {}       # the plan of each measured statement without any suggested index
    vm_wanted: list[tuple[dict, list[str]]] = []
    for s in suggestions:
        started = time.monotonic()
        served = [x["statement"] for x in s.get("serves") or []]
        others = [r for r in trow.get("statement_refs") or [] if r not in served]
        cap = int(cfg["max_measured_per_suggestion"])
        refs = served[:cap] + others[:max(cap - len(served), 0)]
        rec = {**_ident(s), "statements": [], "claimed_not_measured": []}
        for ref in refs:
            f, why = form(ref)
            if f is None:
                if ref in served:
                    rec["claimed_not_measured"].append({"statement": ref, "why": why})
                continue
            b = baseline(ref)
        measured_refs = [r for r in refs if r in bases and bases[r].ok]
        failed = [r for r in refs if r in bases and not bases[r].ok]
        unshaped = [r for r in measured_refs if r not in base_shapes]
        if unshaped and cfg["same_plan_reuse"]:
            base_shapes.update(zip(unshaped, plan_shapes(sb, [form(r)[0] for r in unshaped])))
        if gate is not None:
            why = gate(sb, table, s, {r: bases[r] for r in served if r in bases})
            if why:
                out[_key(s)] = {**_ident(s), "skip": why}
                continue
        name = s["name"]
        variant = {"sql": "", "setup_sql": s["ddl"], "same_results": True}
        try:
            sb.apply_setup(s["ddl"])
        except QueryError as e:
            rec["skip"] = "sandbox_could_not_run"
            rec["error_class"] = _error_class(str(e))
            out[_key(s)] = rec
            log(f"{s['id']} {name}: the index could not be built: {str(e).splitlines()[0][:160]}")
            continue
        try:
            # a partitioned table's index is a parent (relkind I) over one index per partition: their sizes add up
            if getattr(sb, "engine", "") == "sqlite":
                from . import advisor_sqlite
                rec["index_bytes"] = advisor_sqlite.index_bytes(sb, name)
            elif getattr(sb, "engine", "") == "mongodb":
                from . import advisor_mongo
                rec["index_bytes"] = advisor_mongo.index_bytes(sb, s["table"], name)
            else:
                size = sb.rows(f"SELECT coalesce(sum(pg_relation_size(x.oid)), 0) AS bytes FROM pg_class c, LATERAL (SELECT c.oid UNION "
                               f"SELECT relid FROM pg_partition_tree(c.oid)) x WHERE c.relname = '{name.lower()}' AND c.relkind IN ('i', 'I')")
                rec["index_bytes"] = int(size[0]["bytes"]) if size else None
            afters, pending, miss_afters = {}, {}, {}
            # a statement whose plan the index leaves as it was reads what its baseline read: its baseline stands for the
            # run with the index (`same_plan`), and only the statements whose plan changed are run again
            shaped = [r for r in measured_refs if base_shapes.get(r)]
            now = dict(zip(shaped, plan_shapes(sb, [form(r)[0] for r in shaped]))) if shaped else {}
            same_plan = {r for r in shaped if now.get(r) is not None and now[r] == base_shapes[r]}
            for ref in measured_refs:
                f, _ = form(ref)
                m = bases[ref] if ref in same_plan else sb.measure(f["sql"], f["params"], runs)
                afters[ref] = m
                pending[ref] = compares[ref].with_setup({**variant, "sql": f["sql"]}, m)
                if ref in misses:
                    miss_afters[ref] = misses[ref]["measurement"] if ref in same_plan else sb.measure(f["sql"], misses[ref]["params"], runs)
        finally:
            sb.undo_setup(s["ddl"])
        index_only_refs = []
        for ref in measured_refs:
            f, _ = form(ref)
            base, m = bases[ref], afters[ref]
            match, compared = compares[ref].settle({**variant, "sql": f["sql"]}, m, pending[ref])
            v, reason = _verdict(sb, base, m, match, compared, compares[ref].rows_only)
            no_match = None
            if ref in miss_afters:
                # judged on the run where nothing matches as well; its sameness is the matched run's (bench.combined_verdict)
                mb, mm = misses[ref]["measurement"], miss_afters[ref]
                shown = match if mm.ok and mm.result_rows == mb.result_rows else False
                said = bench_mod.verdict(mb, mm, True, compares[ref].rows_only, sb.floor_bytes, sb.floor_rows, match=shown,
                                         why=compared.removeprefix("not compared: ") if shown is None else "", pages_decide=True,
                                         empty_shown=shown is True, typical_empty=True)
                v, reason = bench_mod.combined_verdict(said, (v, reason))
                no_match = {**nomatch.evidence(misses[ref], base), "verdict": said[0], "matched_after": _numbers(m)}
                base, m = mb, mm        # before and after are the run where nothing matches
            row = {"statement": ref, "serves": ref in served, "how": f["how"], **({"finding": f["finding"]} if f.get("finding") else {}),
                   **({"values_from": f["values_from"]} if f.get("values_from") else {}),
                   "before": _numbers(base), "after": _numbers(m), "verdict": v, "reason": reason, "results_match": match if m.ok else None,
                   "compared": compared, "uses_index": _uses(m, name), "index_only": _index_only(m, name),
                   **({"same_plan": True} if ref in same_plan else {}), **({"no_match_run": no_match} if no_match else {}),
                   # local only: what `codecop apply` confirms the index with (never uploaded)
                   "run_sql": f["sql"], "run_params": misses[ref]["params"] if no_match else f["params"]}
            if ref not in served and m.ok and base.read_bytes > sb.floor_bytes and m.read_bytes > cfg["regression_ratio"] * base.read_bytes:
                row["regressed"] = True
                row["verdict"] = "slower"
            if row["index_only"] and ref in served:
                index_only_refs.append(ref)
            rec["statements"].append(row)
        for ref in failed:
            rec["statements"].append({"statement": ref, "serves": ref in served, "verdict": "failed", "how": form(ref)[0]["how"], "reason": bases[ref].error[:240],
                                      "before": _numbers(bases[ref])})
        if any(r.get("serves") and r.get("verdict") in ("win", "mixed") for r in rec["statements"]):
            if getattr(sb, "engine", "") == "sqlite":
                from . import advisor_sqlite
                ic = advisor_sqlite.write_cost(sb, s["table"], s["ddl"], insert_settings)
            elif getattr(sb, "engine", "") == "mongodb":
                from . import advisor_mongo
                ic = advisor_mongo.write_cost(sb, s["table"], s["ddl"], insert_settings)
            else:
                ic = writecost.measure_postgres(sb, sb._name(s["table"]), s["ddl"], insert_settings)
            rec["write_cost"] = ic
            if ic.get("measured"):
                log(f"{s['id']} {name}: insert side x{ic.get('insert_time_ratio')} time, x{ic.get('wal_bytes_ratio')} WAL, "
                    f"x{ic.get('storage_ratio')} size over {ic['rows']:,} rows")
        if index_only_refs and float(cfg["vm_touch_share"]) > 0:
            vm_wanted.append((rec, index_only_refs, s))
        rec["seconds"] = round(time.monotonic() - started, 1)
        out[_key(s)] = rec
        won = sum(1 for r in rec["statements"] if r.get("serves") and r["verdict"] == "win")
        log(f"{s['id']} {name}: {won} of {len(served)} statements it serves read less "
            f"({len(rec['claimed_not_measured'])} claimed, not measured)")
    if vm_wanted:
        _visibility_pass(sb, table, vm_wanted, form, compares, runs, cfg, log)
    if growth_left is not None and int(cfg.get("growth_checks") or 0) > 0:
        # a verified index that saves little at this size: measured again on a larger table before it is called low value
        from . import advisor_growth
        advisor_growth.run(sb, table, suggestions, out, form, runs, cfg, growth_left, log)
    return out


def _visibility_pass(sb, table: str, wanted: list, form, compares, runs: int, cfg: dict, log) -> None:
    """The index-only claims measured again with `vm_touch_share` of the heap pages not all-visible; VACUUM after."""
    real = sb._name(table)
    try:
        state = touch(sb, real, float(cfg["vm_touch_share"]))
    except QueryError as e:
        for rec, refs, s in wanted:
            rec["visibility"] = {"measured": False, "reason": "server_error", "error": str(e)[:200]}
        return
    try:
        touched_base: dict[str, Measurement] = {}
        for rec, refs, s in wanted:
            # the run each statement was judged on: where nothing matches, when that run was measured (nomatch.py)
            run_params = {row["statement"]: row.get("run_params") for row in rec["statements"] if row.get("no_match_run")}
            for ref in refs:
                if ref not in touched_base:
                    f, _ = form(ref)
                    touched_base[ref] = sb.measure(f["sql"], run_params.get(ref) or f["params"], runs)
            afters = {}
            try:
                sb.apply_setup(s["ddl"])
                for ref in refs:
                    f, _ = form(ref)
                    afters[ref] = sb.measure(f["sql"], run_params.get(ref) or f["params"], runs)
            except QueryError as e:
                rec["visibility"] = {"measured": False, "reason": "server_error", "error": str(e)[:200]}
                continue
            finally:
                sb.undo_setup(s["ddl"])
            rec["visibility"] = {"measured": True, **state, "rule": "the verdict of an index-only read is its run with these pages not all-visible"}
            for row in rec["statements"]:
                if row["statement"] in afters:
                    base, m = touched_base[row["statement"]], afters[row["statement"]]
                    match = row.get("results_match")
                    if row.get("no_match_run"):
                        # nothing matches on this run: its sameness is the matched run's (shown in run_table)
                        v, reason = bench_mod.verdict(base, m, True, compares[row["statement"]].rows_only, sb.floor_bytes, sb.floor_rows,
                                                      match=match if m.result_rows == base.result_rows else False, pages_decide=True,
                                                      empty_shown=match is True, typical_empty=True)
                    else:
                        v, reason = _verdict(sb, base, m, match, row.get("compared") or "", compares[row["statement"]].rows_only)
                    row["before_touched"], row["after_touched"] = _numbers(base), _numbers(m)
                    row["honest_verdict"], row["honest_reason"] = v, reason
                    row["fresh_verdict"] = row["verdict"]
            log(f"{s['id']}: index-only reads measured again with {state.get('all_visible_share')} of the pages all-visible")
    finally:
        try:
            sb.execute(f"VACUUM (ANALYZE) {sb._q(real)}")
        except QueryError:
            pass


def _error_class(text: str) -> str:
    from .blockers import error_class
    return error_class(text, "postgres")


def _key(s: dict) -> str:
    """What a record is filed under: the suggestion's fingerprint (stable across runs), its id for an older file."""
    return s.get("fingerprint") or s["id"]


def _ident(s: dict) -> dict:
    return {"id": s["id"], "fingerprint": s.get("fingerprint"), "name": s.get("name"), "table": s.get("table")}


def after_scale(doc: dict, rank: dict, runs: int, largest: float, settings: dict | None = None, insert_settings: dict | None = None,
                log=lambda m: None, on_record=None, engine: str = A.ENGINE, gate=None):
    """The hook bench.run calls per load group and scale; it runs at the largest scale only. Its results are in
    `hook.results` (suggestion fingerprint -> record) for `results_into`; `hook.loaded` the tables it saw built.
    `on_record(results)` is called after each table, so a caller can keep the records written while the bench runs."""
    cfg = A.settings_of(settings)
    by_site, by_hash = candidate_maps(rank)
    results: dict[str, dict] = {}
    seen_loaded: set[str] = set()
    budget = float(cfg.get("max_bench_seconds") or 0)
    spent = [0.0]
    growth_left = [int(cfg.get("growth_checks") or 0)]      # suggestions measured again on a larger table (advisor_growth.py)

    def hook(sb, tables, profile, fraction, findings=None):
        if fraction + 1e-9 < largest or getattr(sb, "engine", "") != engine:
            return None
        loaded = {A.short(t["name"]) for t in tables if t.get("ok")}
        seen_loaded.update(loaded)
        failed = {A.short(t["name"]): t for t in tables if not t.get("ok")}
        by_table: dict[str, list[dict]] = {}
        for s in doc.get("table_suggestions") or []:
            t = A.short(s["table"])
            if _key(s) in results:
                continue
            if t in failed:
                results[_key(s)] = {**_ident(s), "skip": "sandbox_table_not_loaded", "error_class": _error_class(failed[t].get("error") or "")}
            elif t in loaded:
                by_table.setdefault(t, []).append(s)
        from . import benchorder
        heat_t: dict[str, float] = {}
        for c in (rank or {}).get("candidates") or []:
            for tn in c.get("tables") or []:
                heat_t[A.short(tn)] = max(heat_t.get(A.short(tn), -1e9), float(benchorder.HEAT.get(c.get("finding") or "", 0.0)))
        stop = False
        # hottest table first: the time budget (max_bench_seconds, the scan's) leaves the coldest unmeasured
        for t, suggs in sorted(by_table.items(), key=lambda kv: -heat_t.get(kv[0], 0.0)):
            stop = stop or benchorder.checkpoint()
            if stop:
                continue        # the scan's time budget, mode "stop": these stay not benchmarked
            if budget and spent[0] >= budget:
                for s in suggs:
                    results.setdefault(_key(s), {**_ident(s), "skip": "advisor_time_budget", "error_class": "time_budget"})
                continue
            log(f"advisor: {len(suggs)} index suggestion(s) on {t} built and measured as a set")
            began = time.monotonic()
            try:
                results.update(run_table(sb, t, suggs, doc, by_site, by_hash, profile, loaded, runs, cfg, insert_settings, log,
                                         growth_left=growth_left, gate=gate))
            except SandboxError as e:
                why = sb.revive() if hasattr(sb, "revive") else ""
                for s in suggs:
                    results.setdefault(_key(s), {**_ident(s), "skip": "sandbox_could_not_run", "error_class": "server_stopped",
                                                 "error": (why or str(e))[:200]})
            spent[0] += time.monotonic() - began
            for s in suggs:
                for row in (results.get(_key(s)) or {}).get("statements") or []:
                    if row.get("serves") and row.get("finding") and row.get("verdict") not in (None, "failed"):
                        SERVED.setdefault(row["finding"], []).append({**_ident(s), "ddl": s["ddl"], "verdict": row["verdict"],
                                                                      "key": [k.get("column") for k in (s.get("key") or {}).get("columns") or []],
                                                                      "reason": row.get("reason") or ""})
            if budget and spent[0] >= budget:
                log(f"advisor: time budget of {budget:g} s spent ([advisor] max_bench_seconds); the other suggestions are listed, not measured")
            if on_record is not None:
                on_record(results)
        return None
    hook.results = results
    hook.loaded = seen_loaded
    return hook


def bench_record(results: dict[str, dict], largest: float, loaded: set[str] | None, complete: bool) -> dict:
    """What bench.json keeps under `advisor` for this advisor: the records of the largest scale, the tables built there
    (a suggestion on a table not among them was never built) and whether the bench finished."""
    return {"schema_version": A.SCHEMA_VERSION, "engine": A.ENGINE, "complete": complete,
            "scales": [{"fraction": largest, "results": list(results.values())}],
            "loaded": sorted(loaded) if loaded is not None else None}


def apply_record(doc: dict, record: dict | None, insert_settings: dict | None = None, worth_inputs: dict | None = None) -> dict:
    """advisor.json with a bench record's measurements (`bench_record`, from bench.json or the record written while a
    bench ran). Without a record every suggestion is "not benchmarked yet". A record of a bench that did not finish
    judges what it measured; the rest stays not benchmarked."""
    if not record:
        return results_into(doc, {}, bench_ran=False, insert_settings=insert_settings, worth_inputs=worth_inputs)
    results: dict[str, dict] = {}
    for sc in record.get("scales") or []:
        for r in sc.get("results") or []:
            # a record of this version is matched by fingerprint only (ids are places in one run); an older one by its
            # index name
            for k in ((r.get("fingerprint"),) if r.get("fingerprint") else (r.get("name"),)):
                if k:
                    results[k] = r
    # a record rebuilt from an older advisor.json covers the suggestions of that file only: one it does not know was not run
    complete = record.get("complete") is not False and record.get("from") != "advisor.json"
    loaded = set(record["loaded"]) if complete and isinstance(record.get("loaded"), list) else None
    return results_into(doc, results, bench_ran=complete, insert_settings=insert_settings, loaded=loaded, worth_inputs=worth_inputs)


def record_of_doc(doc: dict | None) -> dict | None:
    """A bench record rebuilt from an advisor.json the bench wrote before bench.json kept one: each suggestion's
    measurement, filed under its index name."""
    if not doc or not any(s.get("measured") for s in doc.get("table_suggestions") or []):
        return None
    results = [{**s["measured"], "name": s.get("name"), "fingerprint": s.get("fingerprint")} for s in doc["table_suggestions"] if s.get("measured")]
    return {"schema_version": A.SCHEMA_VERSION, "engine": A.ENGINE, "complete": bool((doc.get("bench") or {}).get("ran")),
            "scales": [{"fraction": None, "results": results}], "loaded": None, "from": "advisor.json"}


def chain(*hooks):
    """Several after_scale hooks as one: the first one's return value is the scale's `groups`."""
    live = [h for h in hooks if h is not None]
    if not live:
        return None

    def hook(sb, tables, profile, fraction, findings=None):
        first = None
        for i, h in enumerate(live):
            got = h(sb, tables, profile, fraction, findings=findings)
            if i == 0:
                first = got
        return first
    return hook


def results_into(doc: dict, results: dict[str, dict], bench_ran: bool, insert_settings: dict | None = None,
                 loaded: set[str] | None = None, worth_inputs: dict | None = None) -> dict:
    """advisor.json with each suggestion's measurements, gain, cost and verdict. `loaded`: the tables the bench built at
    its largest scale (a suggestion on a table the profile does not describe was never built)."""
    for s in doc.get("table_suggestions") or []:
        rec = next((results[k] for k in (s.get("fingerprint"), s.get("name")) if k and k in results), None)
        if rec is None and not s.get("fingerprint"):
            rec = results.get(s["id"])
        if rec is None and bench_ran and loaded is not None and A.short(s["table"]) not in loaded:
            rec = {**_ident(s), "skip": "sandbox_table_not_loaded", "error_class": "not_in_profile"}
        s["measured"] = rec
        if rec and not rec.get("skip"):
            rows = {r["statement"]: r for r in rec.get("statements") or []}
            for x in s.get("serves") or []:
                r = rows.get(x["statement"])
                if r:
                    x.update({k: r.get(k) for k in ("before", "after", "verdict", "reason", "results_match", "index_only", "honest_verdict",
                                                     "before_touched", "after_touched", "how", "finding", "uses_index") if k in r})
                    x["role"] = "measured"
                else:
                    x["role"] = "claimed"
                    x["why_not_measured"] = next((c["why"] for c in rec.get("claimed_not_measured") or [] if c["statement"] == x["statement"]), "")
            s["not_served_checked"] = [{k: r.get(k) for k in ("statement", "before", "after", "verdict", "regressed", "uses_index")}
                                       for r in rec.get("statements") or [] if not r.get("serves")]
            s["read_gain"] = read_gain(s)
            s["write_cost"] = rec.get("write_cost")
            s["size"] = {"index_bytes": rec.get("index_bytes"), "at": "sandbox scale"} if rec.get("index_bytes") is not None else None
            s["visibility"] = rec.get("visibility")
        else:
            for x in s.get("serves") or []:
                x["role"] = "claimed"
                x["why_not_measured"] = (rec or {}).get("skip") or ("no_runnable_form" if bench_ran else "bench_not_run")
        s["verdict"] = A.verdict_of(s, rec, insert_settings, bench_ran, doc.get("settings"), _write_class(s, worth_inputs),
                                    (worth_inputs or {}).get("settings"))
    # alternatives of one index count once, and a negligible saving is not a fix (advisor_worth.py); an index a statement
    # finding already proposes and won with (a permutation of it, a covering twin, a prefix) is that finding's fix
    from . import advisor_worth
    doc["worth"] = advisor_worth.apply(doc, (worth_inputs or {}).get("settings"), (worth_inputs or {}).get("plausible"),
                                       (worth_inputs or {}).get("measured_rows"), (worth_inputs or {}).get("frequency"),
                                       (worth_inputs or {}).get("statement_indexes"), (worth_inputs or {}).get("inventory"))
    doc["summary"] = A.summarize(doc)
    doc["bench"] = {"ran": bench_ran}
    return doc


def _write_class(s: dict, worth_inputs: dict | None) -> dict | None:
    """worth.write_class of the suggestion's table, from the inputs the report weighs statement findings with; None
    without an inventory (the flat limit then)."""
    wi = worth_inputs or {}
    if wi.get("inventory") is None or not s.get("table"):
        return None
    from . import worth
    from .blockers import settings_of
    cache = wi.setdefault("_write_classes", {})
    t = worth.short(s["table"])
    if t not in cache:
        cache[t] = worth.write_class(s["table"], wi["inventory"], None, "postgres", (wi.get("plausible") or {}).get(t),
                                     settings_of(wi.get("settings")))
    return cache[t]


def read_gain(s: dict) -> dict | None:
    """Pages before and after over the served statements that were measured (the honest run for index-only reads),
    and the weighted share of pages saved."""
    rows = [x for x in s.get("serves") or [] if x.get("role") == "measured" and (x.get("before") or {}).get("ok") and (x.get("after") or {}).get("ok")]
    if not rows:
        return None
    before = after = 0
    wsum = saved = 0.0
    for x in rows:
        b = x.get("before_touched") or x["before"]
        a = x.get("after_touched") or x["after"]
        before += int(b.get("pages") or 0)
        after += int(a.get("pages") or 0)
        if b.get("pages"):
            wsum += float(x.get("weight") or 0)
            saved += float(x.get("weight") or 0) * (1 - int(a.get("pages") or 0) / int(b["pages"]))
    return {"pages_before": before, "pages_after": after, "ratio": round(after / before, 4) if before else None,
            "weighted_share_saved": round(saved / wsum, 4) if wsum else None, "statements_measured": len(rows),
            "statements_won": sum(1 for x in rows if (x.get("honest_verdict") or x.get("verdict")) == "win"),
            "statements_claimed": sum(1 for x in s.get("serves") or [] if x.get("role") != "measured")}
