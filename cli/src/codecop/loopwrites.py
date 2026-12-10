"""Writes run once per item of a loop: one INSERT, upsert or DELETE per item against one batched statement.

The loop is in the code (patterns.py reads it from the inventory's `loop_context`: the write may sit in a repository
method several calls below the loop). A pattern of kind `per_item_write` lists the write call sites under one loop that
take the loop's item; the loop benchmark (loopbench.py) runs each member that qualifies (traced calls, the item reaches
the write) through `prepare` and `run_plan` here.

Batched form, by rule, for the clear cases (the write's own statement is the write candidate writes.py built):

  INSERT INTO t (cols) VALUES ($1, ...)               ->  INSERT INTO t (cols) VALUES (...), (...), ...  (one tuple per item)
  ... ON CONFLICT (k) DO UPDATE SET c = $n            ->  ... SET c = EXCLUDED.c  (the value the item inserts for that column)
  DELETE FROM t WHERE k = $1 [AND fixed = $2]         ->  DELETE FROM t WHERE k = ANY(<items>) [AND fixed = $2]

Anything else (an UPDATE whose SET differs per item, a write with several parameters that may take the item) is the
paid step's, never run here.

Same result means the same final table state: every run is inside a transaction that is rolled back; after the N
per-item statements, and after the batched statement, the rows of the written table are hashed (columns a sequence,
a clock or a random default fills left out, as writebench does). Measured: statements (N -> 1), the server's time for
the batch (planning and execution, summed over the per-item statements), WAL bytes, at a few N. Round trips fall from N
to one by construction: counted, not measured (the sandbox is on this machine).

A batch that changes what the code does is never a win, whatever it measures ("Needs another fix"):

  returning_per_row         the statement returns rows (RETURNING): the code reads one per call
  per_item_errors_handled   the loop catches an item's error and goes on: one bad row now fails the whole batch
  loop_reads_rows_it_writes the loop reads the table it writes: a later item may read what an earlier one wrote
  statement_triggers        a statement-level trigger on the table fires once instead of once per item
  conflict_key_twice        two items with the same conflict key: the batch errors (or keeps another row) where the
                            loop's statements did not; measured with a repeated item

PostgreSQL is measured. A SQLite write loop in Rust, Go or Node is measured as one commit per item against one
transaction (loopcommit.py); a MongoDB one as its N commands against one command of the same statements (loopmongo.py);
other SQLite (Python: the driver and Django open transactions of their own) and ClickHouse write loops are found and
planned, not run in this build.
"""

from __future__ import annotations

import hashlib
import re
import time
from collections import Counter, defaultdict

KIND = "per_item_write"
LABEL = "Write per item of a loop"
WRITE_STATEMENTS = ("insert", "update", "delete", "upsert", "merge", "replace")
DEFAULTS = {
    "write_items_small": 10,        # items of the smallest run
    "write_items_typical": 100,     # items of the typical run
    "write_items_heavy": 500,       # items of the heavy run
    "write_runs": 2,                # timed runs of each side; the fastest counts
    # a batch "costs more" only beyond the noise: slower than WORSE_RATIO times the per-item writes AND by more than this
    # many microseconds or the spread of the side's own runs, whichever is larger (+0.03 ms at 10 items is noise)
    "write_noise_floor_us": 500,
}
# reasons of a write loop's member outcome (loopbench.REASONS vocabulary, added there)
REASONS = {
    "fixed": ("write_batch_verified",),
    "blocked": ("write_batch_changes_semantics", "write_batch_costs_more", "write_batch_state_differs"),
    "not_judged": ("write_loop_no_rule", "write_loop_engine_not_run", "write_loop_values_not_chosen"),
}
NEXT_STEP = {
    "write_batch_verified": "batch_the_loop",
    "write_batch_changes_semantics": "read_the_loop_by_hand",
    "write_batch_costs_more": "read_the_loop_by_hand",
    "write_batch_state_differs": "ask_agent_for_loop_variant",
    "write_loop_no_rule": "ask_agent_for_loop_variant",
    "write_loop_engine_not_run": "measure_by_hand",
    "write_loop_values_not_chosen": "check_parameters_select_rows",
}
WORDS = {
    "write_batch_verified": "Fixed: one batched write leaves the table as the per-item writes did, in one statement and no more server time",
    "write_batch_changes_semantics": "Needs another fix: the batched write leaves the same rows, but changes what the code does "
                                     "(rows returned per call, an item's error handled alone, a read of rows written earlier, a "
                                     "statement trigger, or two items with one conflict key)",
    "write_batch_costs_more": "Trade-off: one statement instead of N, but the batch takes the server more time or WAL than the per-item writes",
    "write_batch_state_differs": "Needs another fix: the batched write leaves other rows than the per-item writes",
    "write_loop_no_rule": "Not judged: no rule batches this write (an UPDATE whose values differ per item, or more than one "
                          "parameter that may take the item); left to the paid step",
    "write_loop_engine_not_run": "Not judged: write loops on this engine are found and planned, not run in this build",
    "write_loop_values_not_chosen": "Not judged: values for the items could not be chosen from the sandbox's rows",
}
TRADEOFF_WORDS = {
    "returning_per_row": "the statement returns rows (RETURNING); the code reads them one call at a time",
    "per_item_errors_handled": "the loop handles an item's error and goes on; one bad item would fail the whole batch",
    "loop_reads_rows_it_writes": "the loop also reads the table it writes; a later item may read what an earlier one wrote",
    "statement_triggers": "a statement-level trigger on the table fires once for the batch instead of once per item",
    "conflict_key_twice": "two items with the same conflict key: the batched statement fails or keeps another row",
    "network_work_in_loop": "the loop does network or file work between its writes; a batch written after the loop leaves "
                            "another state when that work fails half way",
}


def settings_of(config: dict | None) -> dict:
    out = dict(DEFAULTS)
    for k, v in (config or {}).items():
        if k in DEFAULTS and isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = int(v)
    return out


# --------------------------------------------------------------------------- patterns (patterns.detect calls this)

def detect(sites: list[dict], cfg: dict, ordinal, set_aside: Counter, set_aside_loops: dict) -> list[dict]:
    """`per_item_write` patterns: write call sites in a loop (any caller hop up to `max_hop`) that take the loop's item.
    A loop that writes the same row every turn (the item does not reach the write) is not one: no batch is the same."""
    from . import patterns as P
    reads_in_loop: dict[tuple, set] = defaultdict(set)
    for s in sites:
        if s.get("statement") in P.READS:
            for lp in s.get("loop_context") or []:
                reads_in_loop[P._loop_key(lp)].update(P._bare_table(t) for t in s.get("tables") or [])
    groups: dict[tuple, dict] = {}
    for s in sites:
        if s.get("statement") not in WRITE_STATEMENTS or s.get("is_test"):
            continue
        one_off = s.get("role") in cfg["one_off_roles"]
        for lp in s.get("loop_context") or []:
            if int(lp.get("hop") or 0) > cfg["max_hop"] or lp.get("uses_loop_var") is False:
                continue
            key = P._loop_key(lp)
            reason = P._set_aside_reason(lp, cfg["fixed_min_items"])
            if reason is None and P.QUEUED.search(str(s.get("sink") or "")):
                reason = "already_batches"      # queued into a batch sent once (pgx Batch.Queue, JDBC addBatch), as for reads
            if reason is None and one_off:
                reason = "one_off_code"
            if reason is not None:
                set_aside[reason] += 1
                set_aside_loops[reason].add(key)
                continue
            g = groups.setdefault(key, {"loop": lp, "members": []})
            if P._trace_rank(lp) < P._trace_rank(g["loop"]):
                g["loop"] = lp
            g["members"].append((s, lp))
    out = []
    for (file, line), g in groups.items():
        lp, members = g["loop"], g["members"]
        certain = any(not P._guessed(mlp) for _, mlp in members)
        guessed_why: Counter = Counter()
        for _, mlp in members:
            guessed_why.update(set(P._guessed(mlp)))
        hops = [int(mlp.get("hop") or 0) for _, mlp in members]
        rows = []
        for s, mlp in sorted(members, key=lambda m: (int(m[1].get("hop") or 0), m[0].get("file") or "", int(m[0].get("line") or 0))):
            m = {"site_id": s.get("id"), "file": s.get("file"), "line": s.get("line"), "symbol": s.get("symbol"),
                 "tables": s.get("tables") or [], "engine": s.get("engine") or "", "role": "per_turn", "hop": int(mlp.get("hop") or 0),
                 "statement": s.get("statement"), "depends_on_loop_var": mlp.get("uses_loop_var"), "verified": not P._guessed(mlp)}
            if mlp.get("path"):
                m["path"] = [str(x) for x in mlp["path"]][:8]
            rows.append(m)
        written = {P._bare_table(t) for s, _ in members for t in (s.get("writes") or s.get("tables") or [])}
        p = {"fingerprint": P._fp(KIND, file, lp.get("function") or "", ordinal(lp)), "kind": KIND, "label": LABEL,
             "engine": P.pattern_engine(rows), "loops": [P._loop_out(lp, ordinal(lp))], "driver": None,
             "members": rows[: cfg["max_members"]], "member_count": len(rows), "member_places": len({(m["file"], m["line"]) for m in rows}),
             "entry_points": P._entry_points(members[0][0]),
             "code": {"evidence": "verified" if certain else "guessed", "hop_min": min(hops), "hop_max": max(hops), "guessed_why": sorted(guessed_why)},
             "changes": [{"change": c, "touches": t, "proof": pr} for c, t, pr in P.CHANGES[KIND]], "unknowns": list(P.UNKNOWNS[KIND])}
        both = sorted(written & reads_in_loop.get((file, line), set()))
        if both:
            p["loop_reads_written"] = both
        out.append(p)
    return out


# --------------------------------------------------------------------------- planning (loopbench.prepare calls this)

def _values_span(sql: str) -> tuple[int, int] | None:
    """(start, end) of the one VALUES tuple of an INSERT, outside quotes: sql[start:end] is `( ... )`."""
    from .writes import _quoted_spans
    spans = [(a, b) for a, b, q in _quoted_spans(sql) if q]

    def quoted(i: int) -> bool:
        return any(a <= i < b for a, b in spans)
    for m in re.finditer(r"\bVALUES\s*\(", sql, re.I):
        if quoted(m.start()):
            continue
        start = m.end() - 1
        depth = 0
        for i in range(start, len(sql)):
            if quoted(i):
                continue
            if sql[i] == "(":
                depth += 1
            elif sql[i] == ")":
                depth -= 1
                if depth == 0:
                    rest = sql[i + 1:].lstrip()
                    return (start, i + 1) if not rest.startswith(",") else None
        return None
    return None


def batch_rule(cand: dict) -> tuple[dict | None, str]:
    """The batched form of a write candidate by rule: {rule, template, tuple_span | key_param}, or (None, why)."""
    wd = cand.get("write") or {}
    sql = (cand.get("baseline_sql") or "").strip().rstrip(";")
    kind = wd.get("kind")
    slots = wd.get("slots") or {}
    if kind in ("insert_values", "upsert") and not re.search(r"\bSELECT\b", sql, re.I):
        span = _values_span(sql)
        if span is None:
            return None, "the INSERT has no single VALUES tuple"
        inside = set(re.findall(r"\$(\d+)\b", sql[span[0]:span[1]]))
        outside = set(re.findall(r"\$(\d+)\b", sql[:span[0]] + sql[span[1]:]))
        tail = sql[span[1]:]
        if outside:
            # ON CONFLICT ... SET col = $n: the item's own value, as EXCLUDED.<the column $n is inserted into>
            col_of = {k[1:]: s.get("column") for k, s in slots.items() if s.get("role") == "insert" and k[1:] in inside}
            missing = [n for n in outside if n not in col_of]
            if missing:
                return None, "a parameter outside the VALUES tuple is not one of the inserted values"

            def excl(m: re.Match) -> str:
                return "EXCLUDED." + '"' + col_of[m.group(1)].replace('"', '""') + '"'
            tail = re.sub(r"\$(\d+)\b", excl, tail)
        return {"rule": "multi_row_values", "head": sql[:span[0]], "tuple": sql[span[0]:span[1]], "tail": tail}, ""
    if kind == "delete":
        target = (wd.get("target") or "").replace('"', "").split(".")[-1].lower()
        eqs = [(k, s) for k, s in slots.items() if s.get("role") == "where" and s.get("op") == "eq" and not s.get("array")
               and (s.get("table") or "").replace('"', "").split(".")[-1].lower() == target]
        if len(eqs) > 1:
            # `id = $1 AND tenant_id = $2`: the item is the row's own key (a unique column), the rest stays as it is per loop
            unique = {c.lower() for c in wd.get("unique") or []} | {"id"}
            keyed = [(k, s) for k, s in eqs if (s.get("column") or "").lower() in unique]
            eqs = keyed if len(keyed) == 1 else eqs
        if len(eqs) != 1:
            return None, "more than one parameter of the DELETE may take the item" if eqs else "the DELETE has no equality on a parameter"
        k, s = eqs[0]
        n = k[1:]
        if len(re.findall(rf"\${n}\b", sql)) != 1 or not re.search(rf"=\s*\${n}\b", sql):
            return None, "the key parameter is not one `column = $n`"
        return {"rule": "delete_any", "key_param": k, "key_column": s.get("column"), "template": sql}, ""
    return None, f"no rule batches a {kind or 'write'} whose values differ per item"


def _loop_text(root, lp: dict) -> str:
    if not root or not lp.get("file"):
        return ""
    from .patterns import Source
    got = Source(root, 400).loop(lp["file"], int(lp.get("line") or 0))
    return got[2] if got else ""


ERRORS_HANDLED = (
    # Go: an `if err != nil {` block in the loop with no return or panic: the loop goes on after a failed item
    re.compile(r"if\s+err\s*!=\s*nil\s*\{(?:(?!\breturn\b|\bpanic\(|\bFatal|\bbreak\b)[^{}])*\}", re.S),
    re.compile(r"\btry\s*\{", re.S),                                    # TypeScript / JavaScript
    re.compile(r"^\s*try\s*:", re.M),                                   # Python
    re.compile(r"\.catch\s*\(|Effect\.(?:catch\w*|either|orElse\w*|ignore\w*)|\bcatch(?:All|Tag|Cause)\s*\("),
)


def tradeoffs(p: dict, cand: dict, root, inventory: dict | None, site: dict | None = None) -> list[str]:
    """What a batch would change in what the code does, read from the statement, the loop and the schema."""
    out = []
    wd = cand.get("write") or {}
    use = (site or {}).get("result_use") or {}
    if wd.get("returning") and not (use.get("returning") and use.get("unused_only")):
        out.append("returning_per_row")     # unless every caller drops what the write hands back (discover's result_use)
    text = _loop_text(root, (p.get("loops") or [{}])[0])
    body = "\n".join(text.splitlines()[1:])
    if body and any(rx.search(body) for rx in ERRORS_HANDLED):
        out.append("per_item_errors_handled")
    target = (wd.get("target") or "").replace('"', "").split(".")[-1].lower()
    if target and target in (p.get("loop_reads_written") or []):
        out.append("loop_reads_rows_it_writes")
    if target and inventory:
        for s in inventory.get("call_sites") or []:
            sql = s.get("sql") or ""
            m = re.search(r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:CONSTRAINT\s+)?TRIGGER\b(.*?)\bON\s+([\w.\"`]+)(.*?)(?:EXECUTE|;|$)", sql, re.I | re.S)
            if m and m.group(2).replace('"', "").replace("`", "").split(".")[-1].lower() == target \
                    and not re.search(r"FOR\s+EACH\s+ROW", m.group(3), re.I):
                out.append("statement_triggers")
                break
    return out


def prepare(p: dict, m: dict, i: int, cand: dict | None, site: dict | None, engine: str, root, inventory: dict | None) -> dict:
    plan = {"id": f"{p['id']}.{i + 1}", "pattern": p["id"], "fingerprint": p["fingerprint"], "kind": KIND, "write_loop": True,
            "site_id": m["site_id"], "file": m.get("file"), "line": m.get("line"), "symbol": m.get("symbol"),
            "tables": m.get("tables") or [], "engine": engine}
    if engine == "mongodb":     # the same statements in one command (loopmongo.py); the command is JSON, not SQL
        from . import loopmongo
        return loopmongo.prepare_write(plan, p, m, site, root, inventory)
    if cand is None or not isinstance(cand.get("write"), dict):
        plan["skip"] = "loop_member_not_runnable"
        plan["why"] = "no write candidate stands for the statement (its text has a run-time part, or a table it writes is not defined)"
        return plan
    plan.update(finding=cand["finding"], cand=cand)
    if engine == "sqlite":      # one commit per item against one transaction (loopcommit.py); no batching rule is needed
        from . import loopcommit
        got = loopcommit.prepare(plan, p, m, cand, site, root, inventory)
        if got is not None:
            return got
    rule, why = batch_rule(cand)
    source = "mechanical"
    if rule is None and m.get("agent_write_batch"):
        # the paid step's batched write: each per-item `$k` an array of the items' values (checked like a rule's batch)
        rule, source = {"rule": "agent_arrays", "template": m["agent_write_batch"].strip().rstrip(";")}, "agent"
    if rule is None:
        plan["skip"], plan["no_rule"] = "write_loop_no_rule", why
        return plan
    plan["rule"] = rule
    plan["variants"] = [{"rule": rule["rule"], "source": source, "sql": describe(rule)}]
    plan["tradeoffs"] = tradeoffs(p, cand, root, inventory, site)
    if engine != "postgres":
        plan["skip"] = "write_loop_engine_not_run"
    return plan


def describe(rule: dict) -> str:
    """The batched statement as the developer writes it (items as a list, not literals)."""
    if rule["rule"] == "multi_row_values":
        return rule["head"] + rule["tuple"] + ", ... /* one tuple per item */" + rule["tail"]
    if rule["rule"] == "agent_arrays":
        return rule["template"]
    return re.sub(rf"=\s*\${rule['key_param'][1:]}\b", f"= ANY(${rule['key_param'][1:]}) /* the items, as an array */", rule["template"])


# --------------------------------------------------------------------------- running (loopbench.run_plan calls this)

def run_plan(sb, plan: dict, cfg_loops: dict, log=lambda msg: None, tables=None) -> dict:
    """The member's N per-item writes against the batched write, at a few N, on PostgreSQL. Every run rolled back."""
    if plan.get("commit_loop"):
        from . import loopcommit
        return loopcommit.run_plan(sb, plan, cfg_loops, log, tables)
    if plan.get("mongo_loop"):
        from . import loopmongo
        return loopmongo.run_write(sb, plan, cfg_loops, log, tables)
    from .writebench import PgWrites, choose_values, render, pg_literal
    from . import writes as W
    started = time.monotonic()
    cfg = settings_of(cfg_loops)
    out = {"id": plan["id"], "pattern": plan["pattern"], "fingerprint": plan["fingerprint"], "site_id": plan["site_id"],
           "write_loop": True, "runs": {}, "variants": []}
    if plan.get("skip"):
        out["skip"] = plan["skip"]
        return out
    bad = [t for t in tables or [] if not t.get("ok") and t["name"] in (plan["cand"].get("tables") or [])]
    if bad:
        out["skip"], out["tables_not_built"] = "sandbox_table_not_loaded", [t["name"] for t in bad]
        return out
    cand, rule = plan["cand"], plan["rule"]
    w = PgWrites(sb, cand, W.settings_of((cand.get("write") or {}).get("settings")), log)
    w.baseline(1)       # the parameter types, a working set of values, and the prelude an upsert's key needs
    types, clock = w.types, getattr(sb, "clock", "") or ""
    wd = cand["write"]
    target = wd.get("target")
    rec = {"index": 0, "rule": rule["rule"], "source": "agent" if rule["rule"] == "agent_arrays" else "mechanical"}
    sizes = [("small", cfg["write_items_small"]), ("typical", cfg["write_items_typical"]), ("heavy", cfg["write_items_heavy"])]
    said = {}
    for which, n in sizes:
        items = _items(w, rule, n, types, clock)
        if len(items) < 2:
            out["skip"] = "write_loop_values_not_chosen"
            return out
        per = [sb.frozen(render(w.sql, v, types)) for v in items]
        batch = _batch_sql(w, rule, items, types, pg_literal, render)
        before = _measure(w, per, cfg["write_runs"])
        after = _measure(w, [batch], cfg["write_runs"])
        h_before, h_after = _state(w, per, target), _state(w, [batch], target)
        same = None if not h_before or not h_after else h_before == h_after
        run = {"items": len(items), "statements_before": len(per), "statements_after": 1, "round_trips_before": len(per), "round_trips_after": 1,
               "before": before, "after": after, "same_final_state": same}
        out["runs"][which] = {"items": len(items), "statements": len(per), "baseline": before}
        rec[which] = run
        said[which] = _verdict(before, after, same, cfg_loops)
        log(f"loop {plan['id']} ({plan.get('symbol') or plan['site_id']}) {rule['rule']} N={len(items)}: {said[which][0]}: {said[which][1]}")
    # two items with one conflict key: the loop's statements take them one after the other; the batch must too
    if wd.get("kind") == "upsert" and rule["rule"] == "multi_row_values":
        items = _items(w, rule, cfg["write_items_small"], types, clock)
        dup = _with_repeated_key(items, wd, rule)
        if dup is not None:
            per = [sb.frozen(render(w.sql, v, types)) for v in dup]
            h_before = _state(w, per, target)
            try:
                h_after = _state(w, [_batch_sql(w, rule, dup, types, pg_literal, render)], target)
                rec["repeated_key"] = {"same_final_state": bool(h_before and h_before == h_after)}
            except Exception as e:       # noqa: BLE001 -- the server refusing the batch is the finding
                rec["repeated_key"] = {"same_final_state": False, "error": str(e)[:200]}
    worst = [s for s in said.values() if s[0] != "same_state_no_more_time"]
    rec["verdict"], rec["reason"] = (worst[0] if worst else ("same_state_no_more_time", "; ".join(f"{k}: {v[1]}" for k, v in said.items())))
    out["variants"].append(rec)
    out["seconds"] = round(time.monotonic() - started, 1)
    return out


def _items(w, rule: dict, n: int, types: dict, clock: str) -> list[dict]:
    """N value sets, one per item: other rows of the table for the copied values, fresh values for a unique column; a
    DELETE's key takes N values the table holds."""
    from .writebench import choose_values, _get
    if rule["rule"] == "delete_any":
        col, kp = rule["key_column"], rule["key_param"]
        rows = _distinct(w, col, n, kp, types)
        return [{**w.values, kp: v} for v in rows]
    target = bare(w.cand["write"].get("target") or "")
    base = w.rows_of(target)
    out = []
    for i in range(n):
        rot = base[i % len(base):] + base[:i % len(base)] if base else []

        def rows_of(t: str, _r=rot):
            return _r if bare(t) == target else w.rows_of(t)
        vals, _ = choose_values(w.cand, types, rows_of, {p: 1000 * (i + 1) for p in types}, clock, w.cfg)
        out.append(vals)
    return out


def bare(name: str) -> str:
    return (name or "").replace('"', "").replace("`", "").split(".")[-1].lower()


def _distinct(w, col: str, n: int, kp: str, types: dict) -> list:
    """N values of the key column among the rows the DELETE's other conditions (as the baseline chose them) select."""
    from .writebench import pg_literal
    t = w.sb._q(w.cand["write"]["target"])
    q = '"' + col.replace('"', '""') + '"'
    fixed = [(s.get("column"), p) for p, s in (w.cand["write"].get("slots") or {}).items()
             if p != kp and s.get("role") == "where" and s.get("op") == "eq" and not s.get("array") and p in w.values
             and bare(s.get("table") or "") == bare(w.cand["write"].get("target") or "")]
    cond = "".join(f' AND "{c}" = {pg_literal(w.values[p], types.get(p) or "")}' for c, p in fixed if c)
    try:
        got = w.sb.rows(f"SELECT DISTINCT {q} AS v FROM {t} WHERE {q} IS NOT NULL{cond} LIMIT {int(n)}")
        if len(got) < 2 and cond:
            got = w.sb.rows(f"SELECT DISTINCT {q} AS v FROM {t} WHERE {q} IS NOT NULL LIMIT {int(n)}")
    except Exception:       # noqa: BLE001
        return []
    return [r["v"] for r in got]


def _batch_sql(w, rule: dict, items: list[dict], types: dict, literal, render) -> str:
    if rule["rule"] == "multi_row_values":
        rows = ",\n".join(render(rule["tuple"], v, types) for v in items)
        return w.sb.frozen(render(rule["head"], items[0], types) + rows + render(rule["tail"], items[0], types))
    if rule["rule"] == "agent_arrays":
        # `$k` (with or without its own `::T[]` cast) -> the array of every item's value of per-item parameter k
        def arr(m: re.Match) -> str:
            p = f"p{m.group(1)}"
            typ = types.get(p) or "text"
            return "ARRAY[" + ", ".join(literal(v.get(p), typ) for v in items) + f"]::{typ}[]"
        return w.sb.frozen(re.sub(r"\$(\d+)\b(?:\s*::\s*[\w\s]+\[\])?", arr, rule["template"]))
    kp = rule["key_param"]
    typ = types.get(kp) or "text"
    arr = "ARRAY[" + ", ".join(literal(v[kp], typ) for v in items) + f"]::{typ}[]"
    sql = re.sub(rf"=\s*\${kp[1:]}\b", f"= ANY({arr})", rule["template"])
    return w.sb.frozen(render(sql, items[0], types))


def _with_repeated_key(items: list[dict], wd: dict, rule: dict) -> list[dict] | None:
    """The items with the last one given the first one's conflict key (its other values its own)."""
    slots = wd.get("slots") or {}
    keys = {c.lower() for c in wd.get("conflict") or []}
    params = [p for p, s in slots.items() if s.get("role") == "insert" and (s.get("column") or "").lower() in keys]
    if not params or len(items) < 2:
        return None
    last = dict(items[-1])
    for p in params:
        last[p] = items[0][p]
    return items[:-1] + [last]


def _measure(w, statements: list[str], runs: int) -> dict:
    """The server's time (planning and execution), pages and WAL of the statements run one after another in one
    transaction (rolled back); the fastest of `runs` runs."""
    import json
    from .writebench import MARK
    best = None
    times: list[float] = []
    for _ in range(max(runs, 1)):
        script = w.sb.SESSION + "BEGIN;\n" + w.prelude + "".join(
            f"\\echo {MARK}\nEXPLAIN (ANALYZE, BUFFERS, WAL, TIMING OFF, SUMMARY ON, FORMAT JSON) {s};\n" for s in statements) + "ROLLBACK;\n"
        plans = [json.loads(c)[0] for c in [c.strip() for c in w.sb._psql(script).split(MARK)[1:]] if c]
        if len(plans) != len(statements):
            raise RuntimeError(f"{len(plans)} of {len(statements)} statements measured")
        tot = {"ok": True, "time_ms": 0.0, "planning_ms": 0.0, "execution_ms": 0.0, "wal_bytes": 0, "pages": 0, "rows_changed": 0}
        bs = getattr(w.sb, "block_size", 8192)
        for pl in plans:
            root = pl["Plan"]
            tot["planning_ms"] += float(pl.get("Planning Time") or 0)
            tot["execution_ms"] += float(pl.get("Execution Time") or 0)
            tot["wal_bytes"] += int(root.get("WAL Bytes") or 0)
            tot["pages"] += int(root.get("Shared Hit Blocks") or 0) + int(root.get("Shared Read Blocks") or 0)
            tot["rows_changed"] += int(root.get("Tuples Inserted") or 0) or int(round(float(((root.get("Plans") or [{}])[0]).get("Actual Rows") or 0)))
        tot["time_ms"] = round(tot["planning_ms"] + tot["execution_ms"], 3)
        tot["read_bytes"] = tot["pages"] * bs
        for k in ("planning_ms", "execution_ms"):
            tot[k] = round(tot[k], 3)
        times.append(tot["time_ms"])
        if best is None or tot["time_ms"] < best["time_ms"]:
            best = tot
    if best is not None and len(times) > 1:
        best["spread_ms"] = round(max(times) - min(times), 3)
    return best


def _state(w, statements: list[str], target: str) -> str | None:
    """Hash of the written table's rows after the statements (volatile columns left out), in a rolled-back transaction."""
    from .writebench import MARK
    vol = w.volatile(target)
    arr = "ARRAY[" + ",".join("'" + c.replace("'", "''") + "'" for c in vol) + "]::text[]" if vol else "ARRAY[]::text[]"
    q = w.sb._q(target)
    script = (w.sb.SESSION + "BEGIN;\n" + w.prelude + "\\o /dev/null\n" + "".join(f"{s};\n" for s in statements) + "\\o\n"
              + f"\\echo {MARK}\nSELECT count(*) || ':' || coalesce(sum(hashtextextended((to_jsonb(r) - {arr})::text, 0)), 0) FROM {q} r;\nROLLBACK;\n")
    got = [c.strip() for c in w.sb._psql(script).split(MARK)[1:]]
    return hashlib.sha1("|".join(got).encode()).hexdigest()[:16] if got else None


def costs_more(t0: float, t1: float, w0: int, w1: int, noise_ms: float) -> bool:
    """The batch takes more server time than the per-item writes beyond the noise (over WORSE_RATIO times and by more than
    `noise_ms`), or writes over WORSE_RATIO times the WAL."""
    from .bench import WORSE_RATIO
    return (t1 > t0 * WORSE_RATIO and t1 - t0 > noise_ms) or bool(w0 and w1 > w0 * WORSE_RATIO)


def noise_of(before: dict, after: dict, cfg: dict | None = None) -> float:
    floor = float(settings_of(cfg)["write_noise_floor_us"]) / 1000
    return max(floor, float(before.get("spread_ms") or 0), float(after.get("spread_ms") or 0))


def _verdict(before: dict, after: dict, same: bool | None, cfg: dict | None = None) -> tuple[str, str]:
    if same is None:
        return "not_shown", "the final states could not be read"
    if same is False:
        return "rejected", "the batched write leaves other rows than the per-item writes"
    t0, t1 = before["time_ms"], after["time_ms"]
    w0, w1 = before["wal_bytes"], after["wal_bytes"]
    words = f"same final state; server time {t0:.2f} -> {t1:.2f} ms (x{(t1 / t0 if t0 else 0):.2f}), WAL {w0:,} -> {w1:,} B"
    if costs_more(t0, t1, w0, w1, noise_of(before, after, cfg)):
        return "costs_more", words
    return "same_state_no_more_time", words


def rejudge(o: dict, cfg: dict | None = None) -> dict:
    """A member outcome that says the batch costs more, judged again from its stored numbers by the rule above (the noise
    floor and the spread): when no size costs more beyond the noise, the batch is verified, or a change of semantics when
    the loop's body says so. Any other outcome as it is."""
    ev = o.get("evidence") or {}
    if o.get("reason") != "write_batch_costs_more" or ev.get("examined_decides"):
        return o
    runs = ev.get("runs") or {}
    floor = float(settings_of(cfg)["write_noise_floor_us"]) / 1000
    for r in runs.values():
        if None in (r.get("time_ms_before"), r.get("time_ms_after")):
            return o
        noise = max(floor, float(r.get("spread_before") or 0), float(r.get("spread_after") or 0))
        if costs_more(float(r["time_ms_before"]), float(r["time_ms_after"]), int(r.get("wal_before") or 0), int(r.get("wal_after") or 0), noise):
            return o
    rest = {k: v for k, v in ev.items() if k != "tradeoff"}
    if ev.get("changes"):
        return {"state": "blocked", "reason": "write_batch_changes_semantics", "next_step": NEXT_STEP["write_batch_changes_semantics"],
                "evidence": {**rest, "tradeoff": True, "costs_more_was_noise": True}}
    return {"state": "fixed", "reason": "write_batch_verified", "next_step": NEXT_STEP["write_batch_verified"],
            "evidence": {**rest, "costs_more_was_noise": True}}


def member_outcome(plan: dict, result: dict | None) -> dict:
    if plan.get("commit_loop"):
        from . import loopcommit
        return loopcommit.member_outcome(plan, result)
    if plan.get("mongo_loop"):
        from . import loopmongo
        return loopmongo.write_outcome(plan, result)

    def done(state, reason, **evidence):
        from .loopbench import NEXT_STEP as LN
        return {"state": state, "reason": reason, "next_step": NEXT_STEP.get(reason) or LN.get(reason, "none"),
                **({"evidence": evidence} if evidence else {})}
    if plan.get("skip"):
        return done("not_judged", plan["skip"], **({"no_rule": plan["no_rule"]} if plan.get("no_rule") else {}))
    if result is None:
        return done("not_judged", "bench_not_run")
    if result.get("skip"):
        return done("not_judged", result["skip"])
    rec = (result.get("variants") or [None])[0]
    if rec is None:
        return done("not_judged", "write_loop_no_rule")
    v = rec.get("verdict")
    numbers = {k: {x: (rec.get(k) or {}).get(x) for x in ("items", "statements_before", "statements_after", "same_final_state")}
               | {"time_ms_before": ((rec.get(k) or {}).get("before") or {}).get("time_ms"),
                  "time_ms_after": ((rec.get(k) or {}).get("after") or {}).get("time_ms"),
                  "wal_before": ((rec.get(k) or {}).get("before") or {}).get("wal_bytes"),
                  "wal_after": ((rec.get(k) or {}).get("after") or {}).get("wal_bytes"),
                  "spread_before": ((rec.get(k) or {}).get("before") or {}).get("spread_ms"),
                  "spread_after": ((rec.get(k) or {}).get("after") or {}).get("spread_ms")}
               for k in ("small", "typical", "heavy") if rec.get(k)}
    if v == "rejected":
        return done("blocked", "write_batch_state_differs", runs=numbers)
    if v == "not_shown":
        return done("not_judged", "sameness_not_shown", runs=numbers)
    trade = list(plan.get("tradeoffs") or [])
    if rec.get("repeated_key", {}).get("same_final_state") is False:
        trade.append("conflict_key_twice")
    if v == "costs_more":
        return done("blocked", "write_batch_costs_more", tradeoff=True, runs=numbers, **({"changes": trade} if trade else {}))
    if trade:
        return done("blocked", "write_batch_changes_semantics", tradeoff=True, changes=trade, runs=numbers)
    return done("fixed", "write_batch_verified", runs=numbers)


def register() -> None:
    """The reasons and words of write loops in the loop benchmark's vocabulary."""
    from . import loopbench as L
    for state, rs in REASONS.items():
        L.REASONS[state] = tuple(dict.fromkeys(tuple(L.REASONS.get(state, ())) + rs))
    L.NEXT_STEP.update(NEXT_STEP)
    L.WORDS.update(WORDS)
    for r in ("write_batch_state_differs", "write_batch_changes_semantics", "write_batch_costs_more"):
        if r not in L.ORDER:
            L.ORDER = (r,) + tuple(L.ORDER)
    for r in ("write_loop_no_rule", "write_loop_values_not_chosen", "write_loop_engine_not_run"):
        if r not in L.ORDER:
            L.ORDER = tuple(L.ORDER[:-1]) + (r, L.ORDER[-1])
    if "write_batch_verified" not in L.ORDER:
        L.ORDER = tuple(L.ORDER) + ("write_batch_verified",)
    from . import loopcommit
    loopcommit.register()
