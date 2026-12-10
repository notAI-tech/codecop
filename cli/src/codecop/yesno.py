"""Counting, or fetching rows, to answer yes or no: the EXISTS / LIMIT form of a read whose result the code only tests.

discover's `result_use` (discover/resultuse.py) says, per read call site, what the code does with the result: the
site's own function, or a caller one or two calls up, compares a count with zero (`count > 0`, `== 0`), tests a list
for being empty (`len(rows) > 0`, `rows.length === 0`, `if not rows`), or compares with a small number (`count > 1`).
When at least one such use exists and the statement is a plain read, a variant by rule asks the same question and stops
at the first rows:

  SELECT count(*) FROM <rest>            ->  SELECT EXISTS (SELECT 1 FROM <rest>)                 (yes / no)
                                         ->  SELECT count(*) FROM (SELECT 1 FROM <rest> LIMIT k) t   (at least k)
  SELECT <columns> FROM <rest> [ORDER]   ->  the same, with SELECT 1 ... LIMIT 1 (or LIMIT k)
  ClickHouse                             ->  SELECT count() FROM (SELECT 1 FROM <rest> LIMIT k)

A statement with GROUP BY, HAVING, DISTINCT, a set operation, a window, a CTE or an aggregate other than count(*) is not
rewritten by rule.

Proof, in the sandbox: the answer the code computes (count >= k, or rows >= k) from the statement and from the variant,
on the generated data with the run's parameters, and on empty tables (PostgreSQL: every table the statement reads
emptied inside a transaction that is rolled back); both must agree in both cases. Then the reads: fixed only when the
variant reads less (pages on PostgreSQL) than the statement; the same reads is "nothing to gain". The change is for the
callers that only test the result: a caller that uses the count or the rows keeps the statement (`callers_using_value`).

yesno.json (FILE): per site, the plan, the measurements and the outcome (blockers' four states). No agent, no network.
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone

FILE = "yesno.json"
SCHEMA_VERSION = 1
DEFAULTS = {"runs": 2, "max_sites": 500,
            # the reads' sandbox time in a run, at most (0: no bound); reads not run by then stay "not benchmarked yet"
            "max_bench_seconds": 900}
REASONS = {
    "fixed": ("yes_no_form_verified",),
    "blocked": ("yes_no_answer_differs",),
    "not_judged": ("yes_no_no_rule", "yes_no_no_candidate", "yes_no_empty_case_not_shown", "sandbox_table_not_loaded",
                   "sandbox_could_not_run", "other_engine_run", "bench_not_run", "statement_known_at_run_time", "yes_no_callers_use_rows"),
    "nothing_to_gain": ("yes_no_reads_no_less",),
}
NEXT_STEP = {
    "yes_no_form_verified": "use_exists_form_in_callers_that_test",
    "yes_no_answer_differs": "read_the_statement_by_hand",
    "yes_no_no_rule": "ask_agent_for_variant",
    "yes_no_no_candidate": "ask_agent_for_statement",
    "yes_no_empty_case_not_shown": "measure_by_hand",
    "yes_no_reads_no_less": "none",
    "yes_no_callers_use_rows": "read_the_callers_by_hand",
    "sandbox_table_not_loaded": "fix_table_build",
    "sandbox_could_not_run": "read_the_server_error",
    "other_engine_run": "run_codecop_bench_for_that_engine",
    "bench_not_run": "run_codecop_bench",
    "statement_known_at_run_time": "ask_agent_for_statement",
}
WORDS = {
    "yes_no_form_verified": "Fixed: the EXISTS / LIMIT form gives the code's yes/no answer, with rows and on empty tables, and reads less",
    "yes_no_answer_differs": "Needs another fix: the EXISTS / LIMIT form answered otherwise than the statement",
    "yes_no_no_rule": "Not judged: no rule writes the yes/no form of this statement (GROUP BY, DISTINCT, a CTE, a set operation)",
    "yes_no_no_candidate": "Not judged: the statement has no runnable form (its text has a run-time part, or a table is not defined)",
    "yes_no_empty_case_not_shown": "Not judged: the answer on empty tables could not be compared on this engine",
    "yes_no_reads_no_less": "Nothing to gain: the yes/no form reads as much as the statement",
    "yes_no_callers_use_rows": "Not judged: a caller uses the rows or the count, not only whether there are any",
}


def settings_of(config: dict | None) -> dict:
    out = dict(DEFAULTS)
    for k, v in (config or {}).items():
        if k in DEFAULTS and isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = int(v)
    return out


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- the variant, by rule

def _top_level(sql: str):
    """(index, depth) of each character outside quotes, with the bracket depth there."""
    depth, quote, i = 0, "", 0
    while i < len(sql):
        c = sql[i]
        if quote:
            if c == quote:
                quote = ""
            i += 1
            continue
        if c in "'\"`":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        yield i, depth
        i += 1


def _find_top(sql: str, word: str, start: int = 0) -> int:
    rx = re.compile(rf"\b{word}\b", re.I)
    tops = {i for i, d in _top_level(sql) if d == 0}
    for m in rx.finditer(sql, start):
        if m.start() in tops:
            return m.start()
    return -1


COUNT_STAR = re.compile(r"^\s*(?:CAST\s*\(\s*)?count\s*\(\s*(?:\*|1)?\s*\)(?:\s*(?:::\s*\w+|AS\s+\w+\s*\)))?(?:\s+AS\s+[\w\"`]+)?\s*$", re.I)


def variant(sql: str, engine: str, k: int) -> tuple[dict | None, str]:
    """({sql, form: count|rows, k}, "") or (None, why not)."""
    s = sql.strip().rstrip(";")
    if re.match(r"^\s*SELECT\s+(?:NOT\s+)?EXISTS\b", s, re.I):
        return None, "already a yes/no form"
    if not re.match(r"^\s*SELECT\b", s, re.I):
        return None, "not a plain SELECT (a CTE or another statement)"
    from .winrules import locks
    if locks(s):
        return None, "a row-locking clause (FOR UPDATE / FOR SHARE): the yes/no form would drop the lock"
    frm = _find_top(s, "FROM")
    if frm < 0:
        return None, "no FROM"
    for word in ("GROUP", "HAVING", "UNION", "INTERSECT", "EXCEPT", "WINDOW", "OVER", "DISTINCT"):
        if _find_top(s, word) >= 0:
            return None, f"{word} at the top level"
    cols = s[len(re.match(r"^\s*SELECT\s+", s, re.I).group(0)):frm]
    form = "count" if COUNT_STAR.match(cols) else "rows"
    if form == "rows" and re.search(r"\b(?:count|sum|avg|min|max|uniq\w*|any|argMax|argMin|groupArray)\s*\(", cols, re.I):
        return None, "an aggregate other than count(*)"
    rest = s[frm:]
    # the order and the limit of the rows read do not change whether there are k of them
    cut = len(rest)
    for word in ("ORDER", "LIMIT", "OFFSET", "FOR", "SETTINGS", "FORMAT"):
        j = _find_top(rest, word)
        if j >= 0:
            cut = min(cut, j)
    tail = rest[cut:]
    if re.search(r"\bOFFSET\b", tail, re.I):
        return None, "an OFFSET"
    m = re.search(r"\bLIMIT\s+(\d+)\b", tail, re.I)
    if form == "rows" and m and int(m.group(1)) <= k:
        return None, "already reads at most the rows it needs (LIMIT)"
    body = rest[:cut].rstrip()
    if engine == "clickhouse":
        out = f"SELECT count() AS codecop_n FROM (SELECT 1 {body} LIMIT {k})"
    elif k == 1:
        out = f"SELECT EXISTS (SELECT 1 {body}) AS codecop_exists"
    else:
        out = f"SELECT count(*) AS codecop_n FROM (SELECT 1 {body} LIMIT {k}) codecop_t"
    return {"sql": out, "form": form, "k": k, "rule": "exists" if k == 1 and engine != "clickhouse" else "limit_k"}, ""


def answer(rows: list[dict], form: str, k: int, is_variant: bool) -> bool | None:
    """The yes/no the code computes from a result: count >= k, or at least k rows."""
    if is_variant:
        if not rows:
            return None
        v = next(iter(rows[0].values()))
        if isinstance(v, bool):
            return v
        if isinstance(v, str) and v.lower() in ("t", "f", "true", "false"):
            return v.lower() in ("t", "true")
        return int(v) >= k
    if form == "count":
        if not rows:
            return False
        v = next(iter(rows[0].values()))
        return int(v or 0) >= k
    return len(rows) >= k


# --------------------------------------------------------------------------- plans

def _k(rec: dict) -> int:
    ks = [int(u.get("n") or 0) for u in rec.get("callers") or [] if u.get("use") in ("exists", "at_least")]
    return max([1] + [x for x in ks if x > 1])


POSTGREST_ONE = re.compile(r"\.(?:single|maybe_?[sS]ingle)\s*\(|\bhead\s*[:=]\s*(?:true|True)")


def prepare(inventory: dict, rank: dict | None, settings: dict | None = None) -> list[dict]:
    """One plan per read call site whose result some code only tests: its candidate, the variant, or why not."""
    cfg = settings_of(settings)
    engine = (rank or {}).get("engine") or ""
    by_site = {str(c["id"]): c for c in (rank or {}).get("candidates") or []
               if c.get("id") and c.get("baseline_sql") and c.get("sql_from") != "query_log" and not isinstance(c.get("write"), dict)}
    loaded = {d["name"].split(".")[-1].lower(): d for d in (rank or {}).get("table_definitions") or []}
    plans = []
    for s in inventory.get("call_sites") or []:
        rec = s.get("result_use") or {}
        if s.get("is_test") or not rec.get("exists_only"):
            continue
        if (str((s.get("orm") or {}).get("library") or "").startswith("supabase")
                and POSTGREST_ONE.search(str(s.get("expr") or ""))):
            continue        # PostgREST: .single() / .maybeSingle() is one row by contract, head: true returns no body
        k = _k(rec)
        tests = [u for u in rec.get("callers") or [] if u.get("use") in ("exists", "at_least")]
        plan = {"id": f"YN-{len(plans) + 1:03d}", "site_id": s.get("id"), "file": s.get("file"), "line": s.get("line"),
                "symbol": s.get("symbol"), "engine": s.get("engine") or "", "k": k,
                "tests": [{k2: u.get(k2) for k2 in ("hop", "file", "line", "function", "use", "n", "test") if u.get(k2) is not None} for u in tests][:8],
                "callers_testing": len(tests), "callers_using_value": rec.get("uses_value", 0),
                # callers whose use was not followed to a test or a value (handed on further, only counted, sampled)
                "callers_other": len(rec.get("callers") or []) - len(tests) - int(rec.get("uses_value", 0) or 0)}
        if s.get("engine") and engine and s["engine"] != engine:
            plan["skip"] = "other_engine_run"
            plans.append(plan)
            continue
        cand = by_site.get(str(s.get("id")))
        if cand is None and loaded:
            from .loopbench import synthesize
            cand, _why = synthesize(s, loaded, engine, inventory)
            if cand is not None:
                plan["synthesized"] = True
        if cand is None:
            plan["skip"] = "yes_no_no_candidate"
            plans.append(plan)
            continue
        v, why = variant(cand["baseline_sql"], engine, k)
        if why == "already a yes/no form":
            continue        # SELECT EXISTS (...) already stops at the first row
        plan.update(finding=cand.get("finding"), cand=cand)
        if v is None:
            plan["skip"], plan["no_rule"] = "yes_no_no_rule", why
        else:
            plan["variant"] = v
            from .blockers import unbound_parts
            left = unbound_parts(cand["baseline_sql"], set(cand.get("params") or {}) | set(cand.get("synthesized") or {}))
            if left:
                plan["skip"] = "statement_known_at_run_time"
        plans.append(plan)
        if len(plans) >= cfg["max_sites"]:
            break
    return plans


# --------------------------------------------------------------------------- running

def _params(sb, plan: dict, profile: dict | None) -> dict | None:
    from . import fidelity
    params = fidelity.params_of(plan["cand"], profile or {})
    for name, where in (plan["cand"].get("synthesized") or {}).items():
        if name in params:
            continue
        q = (f"SELECT {where['column']} AS v FROM {where['table']} WHERE {where['column']} IS NOT NULL "
             f"GROUP BY {where['column']} ORDER BY count(*) DESC LIMIT 1")
        got = sb.rows(q)
        if not got:
            return None
        params[name] = got[0]["v"]
    return params


def _empty_pg(sb, plan: dict, params: dict) -> tuple[bool | None, bool | None]:
    """Both answers with every table the statement reads emptied, inside a transaction that is rolled back."""
    from .engines.postgres import MARK, render_params
    tables = ", ".join(sb._q(t) for t in plan["cand"].get("tables") or [])
    if not tables:
        return None, None
    v = plan["variant"]
    base = sb.frozen(render_params(plan["cand"]["baseline_sql"].strip().rstrip(";"), params))
    var = sb.frozen(render_params(v["sql"], params))
    script = (sb.SESSION + f"BEGIN;\nTRUNCATE {tables} CASCADE;\n"
              + f"\\echo {MARK}\nSELECT coalesce(json_agg(t), '[]'::json) FROM ({base}) t;\n"
              + f"\\echo {MARK}\nSELECT coalesce(json_agg(t), '[]'::json) FROM ({var}) t;\nROLLBACK;\n")
    got = [json.loads(c) for c in [c.strip() for c in sb._psql(script).split(MARK)[1:]] if c]
    if len(got) != 2:
        return None, None
    return answer(got[0], v["form"], v["k"], False), answer(got[1], v["form"], v["k"], True)


def run_plan(sb, plan: dict, cfg: dict, tables=None, profile=None, log=lambda msg: None) -> dict:
    from . import loopbench
    started = time.monotonic()
    out = {"id": plan["id"], "site_id": plan["site_id"]}
    if plan.get("skip"):
        out["skip"] = plan["skip"]
        return out
    bad = [t for t in tables or [] if not t.get("ok") and t["name"] in (plan["cand"].get("tables") or [])]
    if bad:
        out["skip"], out["tables_not_built"] = "sandbox_table_not_loaded", [t["name"] for t in bad]
        return out
    params = _params(sb, plan, profile)
    if params is None:
        out["skip"] = "sandbox_could_not_run"
        out["error"] = "no value for a parameter in the sandbox's rows"
        return out
    v = plan["variant"]
    froz = getattr(sb, "frozen", lambda x: x)
    base_rows = sb.rows(froz(plan["cand"]["baseline_sql"]), params)
    var_rows = sb.rows(froz(v["sql"]), params)
    a0, a1 = answer(base_rows, v["form"], v["k"], False), answer(var_rows, v["form"], v["k"], True)
    out["with_rows"] = {"statement": a0, "variant": a1, "statement_rows": len(base_rows) if v["form"] == "rows" else
                        (next(iter(base_rows[0].values())) if base_rows else 0)}
    if getattr(sb, "engine", "") == "postgres" and hasattr(sb, "_psql"):
        e0, e1 = _empty_pg(sb, plan, params)
        out["empty_tables"] = {"statement": e0, "variant": e1}
    base_m = loopbench.measure_many(sb, plan["cand"]["baseline_sql"], [params] * max(int(cfg["runs"]), 1))
    var_m = loopbench.measure_many(sb, v["sql"], [params] * max(int(cfg["runs"]), 1))
    n = max(int(cfg["runs"]), 1)
    out["before"] = {"ok": base_m.ok, "read_rows": base_m.read_rows // n, "read_bytes": base_m.read_bytes // n,
                     "duration_ms": round(base_m.duration_ms / n, 3), **({"error": base_m.error[:200]} if not base_m.ok else {})}
    out["after"] = {"ok": var_m.ok, "read_rows": var_m.read_rows // n, "read_bytes": var_m.read_bytes // n,
                    "duration_ms": round(var_m.duration_ms / n, 3), **({"error": var_m.error[:200]} if not var_m.ok else {})}
    if base_m.ok and var_m.ok:
        out["reads"] = loopbench.reads_change(base_m, var_m, getattr(sb, "pages_decide", False))
    out["seconds"] = round(time.monotonic() - started, 2)
    o = outcome(plan, out)
    log(f"yes/no {plan['id']} ({plan.get('symbol') or plan['site_id']}) {v['rule']}: {o['state']} ({o['reason']}); with rows "
        f"{a0}/{a1}, empty {out.get('empty_tables', {}).get('statement')}/{out.get('empty_tables', {}).get('variant')}; "
        f"read {out['before'].get('read_bytes', 0):,} -> {out['after'].get('read_bytes', 0):,} B, rows {out['before'].get('read_rows', 0):,} -> "
        f"{out['after'].get('read_rows', 0):,}")
    return out


def outcome(plan: dict, result: dict | None) -> dict:
    def done(state, reason, **ev):
        return {"state": state, "reason": reason, "next_step": NEXT_STEP[reason], **({"evidence": ev} if ev else {})}
    if plan.get("skip"):
        return done("not_judged", plan["skip"], **({"no_rule": plan["no_rule"]} if plan.get("no_rule") else {}))
    if result is None:
        return done("not_judged", "bench_not_run")
    if result.get("skip"):
        return done("not_judged", result["skip"])
    w, e = result.get("with_rows") or {}, result.get("empty_tables") or {}
    if w.get("statement") is None or w.get("statement") != w.get("variant"):
        return done("blocked", "yes_no_answer_differs", with_rows=w)
    if e.get("statement") is not None and e.get("statement") != e.get("variant"):
        return done("blocked", "yes_no_answer_differs", empty_tables=e)
    if not (result.get("before") or {}).get("ok") or not (result.get("after") or {}).get("ok"):
        return done("not_judged", "sandbox_could_not_run")
    if e.get("statement") is None:
        return done("not_judged", "yes_no_empty_case_not_shown", with_rows=w)
    r = result.get("reads") or {}
    b, a = result["before"], result["after"]
    less = (a["read_bytes"] < b["read_bytes"]) if r.get("bytes_ratio") is not None else (a["read_rows"] < b["read_rows"])
    if r.get("worse") or not less:
        return done("nothing_to_gain", "yes_no_reads_no_less", reads=r)
    from .winrules import yes_no_shown
    if not yes_no_shown(plan):
        # a caller uses the rows or the count (or its use was not followed): the yes/no form is not its answer
        return done("not_judged", "yes_no_callers_use_rows", reads=r, callers_using_value=int(plan.get("callers_using_value") or 0),
                    callers_other=int(plan.get("callers_other") or 0))
    return done("fixed", "yes_no_form_verified", reads=r, with_rows=w, empty_tables=e)


class Collector:
    """The hook bench.run calls per load group: the plans whose candidate this group loaded."""

    def __init__(self, plans: list[dict], settings: dict | None = None, log=lambda msg: None):
        self.plans, self.cfg, self.log = plans, settings_of(settings), log
        self.done: dict[str, dict] = {}
        self.spent = 0.0

    def __call__(self, sb, tables, profile, fraction, findings=None):
        limit = float(self.cfg.get("max_bench_seconds") or 0)
        began = time.monotonic()
        try:
            return self._run(sb, tables, profile, fraction, findings, (began + limit - self.spent) if limit else None)
        finally:
            self.spent += time.monotonic() - began

    def _run(self, sb, tables, profile, fraction, findings, until):
        loaded = {t["name"] for t in tables or [] if t.get("ok")}
        from . import benchorder
        for p in benchorder.hottest(self.plans, lambda p: p.get("finding")):
            if p.get("skip") or (p["id"] in self.done and self.done[p["id"]].get("fraction", 0) >= fraction):
                continue
            if benchorder.checkpoint() or (until is not None and time.monotonic() >= until):
                break       # the time budget's mode "stop", or max_bench_seconds: the rest stay not benchmarked
            if findings is not None and p.get("finding") not in set(findings) and not (p.get("synthesized") and set(p["cand"]["tables"]) <= loaded):
                continue
            try:
                r = run_plan(sb, p, self.cfg, tables, profile, self.log)
            except Exception as e:      # noqa: BLE001 -- one statement CodeCop could not handle is its own result
                r = {"id": p["id"], "site_id": p["site_id"], "skip": "sandbox_could_not_run", "error": f"{type(e).__name__}: {e}"[:300]}
            r["fraction"] = fraction
            self.done[p["id"]] = r
        return None


def results_doc(plans: list[dict], collector: Collector | None, engine: str | None = None) -> dict:
    entries = []
    for p in plans:
        r = (collector.done.get(p["id"]) if collector else None)
        e = {k: p.get(k) for k in ("id", "site_id", "file", "line", "symbol", "engine", "k", "tests", "callers_testing",
                                   "callers_using_value", "callers_other", "finding", "no_rule") if p.get(k) is not None}
        if p.get("variant"):
            e["variant"] = {k: p["variant"][k] for k in ("rule", "form", "k", "sql")}
            e["statement"] = p["cand"]["baseline_sql"]
        e["result"] = r
        e["outcome"] = outcome(p, r)
        entries.append(e)
    states = {s: 0 for s in REASONS}
    reasons: dict[str, int] = {}
    for e in entries:
        states[e["outcome"]["state"]] += 1
        reasons[e["outcome"]["reason"]] = reasons.get(e["outcome"]["reason"], 0) + 1
    return {"schema_version": SCHEMA_VERSION, "generated_at": now(), "engine": engine, "sites": entries,
            "outcomes": {"states": states, "reasons": reasons}}
