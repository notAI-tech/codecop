"""plan_query, minimal form: the agent says what data it needs; CodeCop says how to read it well, and measures candidates.

Two modes, chosen by `[assist] plan_writer` and the call's `writer`, and enforced as selected:

  caller   (default) the calling agent writes the candidates and CodeCop's rules add theirs; CodeCop spends nothing on an
           agent. With no candidate passed, the answer is what the agent needs to write one well: the tables, their
           columns and types, the existing indexes, sizes, the cheapest access path for the spec's filters and sort, and
           a statement the rules wrote from the spec (not measured). Then it asks the agent to call check_query.
  codecop  CodeCop's own agent writes up to three candidates (agent.py through budget.Run: the run budget, the ledger,
           a per-call ceiling of `[assist] max_call_usd`, a session ceiling), and they are measured like the caller's.
           Selected per call, it runs only when `[assist] codecop_writer_allowed` is true; otherwise the call is refused
           and says so, never silently switched to the other mode.

With candidates, the first one (or the statement the rules wrote from the spec, when the spec is given) is the
reference: the others are measured against it with the same-rows check, as check_query does. Two candidates that
return different rows are never ranked against each other as better.

Left for the next slice: thorough level (two sizes, more candidates), candidates grouped by result hash with no
reference, diff input, a spec's "deep pages" and "how hot" weighting.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import assist
from .assist import short


def _ident(name: str) -> str:
    return name if re.fullmatch(r"[a-z_][a-z0-9_]*", name or "") else '"' + str(name).replace('"', '""') + '"'


SPEC_OPS = {"=": "=", "eq": "=", "<": "<", "<=": "<=", ">": ">", ">=": ">=", "in": "= ANY", "like": "LIKE", "is null": "IS NULL",
            "is not null": "IS NOT NULL", "!=": "<>", "<>": "<>"}


def statement_from_spec(spec: dict, ctx: assist.Context) -> tuple[str | None, list[str]]:
    """A SELECT written by rule from a small spec: {from, fields, filter: [{col, op}], sort: [{col, dir}], page: {size}}."""
    notes: list[str] = []
    table = short(str(spec.get("from") or (spec.get("tables") or [""])[0] or ""))
    if not table:
        return None, ["the spec names no table (from)"]
    d = ctx.definitions.get(table)
    cols = assist._columns_of(d) if d else {}
    if d is None:
        notes.append(f"no definition of {table} in the scan")
    fields = [str(f) for f in spec.get("fields") or []] or ["*"]
    unknown = [f for f in fields if f != "*" and cols and f.lower() not in cols]
    if unknown:
        notes.append(f"field(s) not in {table}: {', '.join(unknown)}")
    where, n = [], 0
    for f in spec.get("filter") or spec.get("filters") or []:
        col, op = str(f.get("col") or f.get("column") or ""), str(f.get("op") or "=").lower()
        if not col:
            continue
        if cols and col.lower() not in cols:
            notes.append(f"filter column {col} not in {table}")
        sql_op = SPEC_OPS.get(op, "=")
        if sql_op in ("IS NULL", "IS NOT NULL"):
            where.append(f"{_ident(col)} {sql_op}")
        elif sql_op == "= ANY":
            n += 1
            where.append(f"{_ident(col)} = ANY(${n})")
        else:
            n += 1
            where.append(f"{_ident(col)} {sql_op} ${n}")
    order = [f"{_ident(str(s.get('col') or s.get('column')))}{' DESC' if str(s.get('dir') or '').lower() == 'desc' else ''}"
             for s in spec.get("sort") or [] if s.get("col") or s.get("column")]
    page = spec.get("page") or {}
    size = int(page.get("size") or 0) if isinstance(page, dict) else 0
    sql = f"SELECT {', '.join(_ident(f) if f != '*' else '*' for f in fields)} FROM {_ident(table)}"
    if where:
        sql += " WHERE " + " AND ".join(where)
    if order:
        sql += " ORDER BY " + ", ".join(order)
    if size:
        sql += f" LIMIT {size}"
    return sql, notes


def tables_for(intent: str, spec: dict | None, ctx: assist.Context) -> list[str]:
    names = []
    for t in [(spec or {}).get("from")] + list((spec or {}).get("tables") or []):
        if t and short(str(t)) in ctx.definitions:
            names.append(short(str(t)))
    words = set(re.findall(r"[a-z_][a-z0-9_]*", (intent or "").lower()))
    for t in ctx.definitions:
        if t in words or t.rstrip("s") in words or (t + "s") in words:
            names.append(t)
    return list(dict.fromkeys(names))[:6]


def access_paths(ctx: assist.Context, table: str, sql: str) -> list[str]:
    """Which existing index serves the statement's filters and sort, in words ([claimed]: the rules' reading, not measured)."""
    from .access_postgres import table_access
    d = ctx.definitions.get(table)
    if not d or ctx.engine != "postgres" or not sql:
        return []
    try:
        acc = table_access(d["create_sql"], d["name"], sql)
    except Exception:       # noqa: BLE001
        return []
    out = []
    for f in acc.get("filters") or []:
        out.append(f"filter {f['column']} ({f['op']}): " + (f"served by {', '.join(f['indexes'])}" if f.get("indexes") else "no index serves it"))
    if acc.get("sort"):
        by = [ix["name"] for ix in acc.get("indexes") or [] if ix.get("serves_sort")]
        out.append("sort " + ", ".join(s["column"] + (" desc" if s.get("desc") else "") for s in acc["sort"]) + ": "
                   + (f"served by {', '.join(by)}" if by else "no index serves it: every matching row is read and sorted"))
    return out


def plan(ctx: assist.Context, *, intent: str = "", spec: dict | None = None, candidates: Any = None, writer: str | None = None,
         effort: str | None = None, wait_s: float | None = None, settings: dict | None = None, session: str = "",
         ensure_sandbox=None, spend: dict | None = None, ask_id: str = "") -> dict:
    settings = settings or assist.settings_of(None)
    writer = (writer or settings["plan_writer"]).lower()
    if writer not in assist.WRITERS:
        raise ValueError(f"writer must be one of {', '.join(assist.WRITERS)}")
    spec = spec if isinstance(spec, dict) else {}
    ctx.refresh()
    tables = tables_for(intent, spec, ctx)
    spec_sql, spec_notes = statement_from_spec(spec, ctx) if spec else (None, [])
    cands, refused = assist.clean_candidates(candidates, int(settings["max_candidates"]))
    rec = assist.start_record(ctx, "plan", {"intent": intent[:2000], "spec": spec, "candidates": cands, "writer": writer}, effort or "auto",
                              settings, session, ask_id)
    rec["caveats"] = assist.caveats_for(ctx, rec) + refused + spec_notes
    if writer == "codecop":
        if not settings["codecop_writer_allowed"]:
            rec.update(status="done", finished_at=assist.now(),
                       verdict={"state": "could_not_be_judged", "words": assist.STATE_WORDS["could_not_be_judged"],
                                "reason": "codecop_writer_not_allowed", "level": "instant"},
                       next="CodeCop's writer is switched off ([assist] codecop_writer_allowed = false): write the candidates "
                            "yourself and pass them (writer = caller)")
            return assist.save(ctx.out, rec)
        got = write_candidates(ctx, intent, spec, tables, settings, spend or {})
        rec["cost"]["agent_usd"] = round(float(got.get("cost_usd") or 0.0), 4)
        rec["writer"] = {k: got.get(k) for k in ("model", "cost_usd", "estimate_usd", "error", "budget") if got.get(k) is not None}
        if got.get("error"):
            rec["caveats"].append(f"CodeCop's writer: {got['error']}")
        written, _ = assist.clean_candidates(got.get("candidates") or [], int(settings["max_candidates"]))
        cands = cands + [{**c, "note": c.get("note") or "written by CodeCop's agent"} for c in written]
        rec["inputs"]["written_by_codecop"] = written
    reference = spec_sql or (cands[0]["sql"] if cands else None)
    rest = cands if spec_sql else cands[1:]
    if reference is None or (writer == "caller" and not cands):
        # nothing to measure yet: what the agent needs to write a candidate well
        rec["guide"] = guide(ctx, tables, spec_sql)
        rec["use"] = {"sql": spec_sql, "setup": [], "from": "rule: written from your spec (not measured)"} if spec_sql else None
        rec.update(status="done", finished_at=assist.now(),
                   verdict={"state": "could_not_be_judged", "words": assist.STATE_WORDS["could_not_be_judged"],
                            "reason": "no_candidate_yet", "level": "instant"},
                   next="write the statement (start from the rule's statement above when it fits), then call check_query with it as "
                        "`sql` and any alternative as `candidates`; or call plan_query again with `candidates`")
        return assist.save(ctx.out, rec)
    # measure: the reference as the statement, the rest as candidates (check_query's path)
    extra = {"guide": guide(ctx, tables, reference), "caveats": rec["caveats"], "cost": {"agent_usd": rec["cost"]["agent_usd"]},
             **({"writer": rec["writer"]} if rec.get("writer") else {})}
    return assist.check(ctx, sql=reference, candidates=rest, effort=effort, wait_s=wait_s, settings=settings, session=session,
                        ensure_sandbox=ensure_sandbox, kind="plan", inputs={**rec["inputs"], "reference": reference}, extra=extra,
                        ask_id=rec["id"])


def guide(ctx: assist.Context, tables: list[str], sql: str | None) -> list[dict]:
    out = []
    facts = {f["table"]: f for f in assist.table_facts(ctx, tables)}
    for t in tables:
        d = ctx.definitions.get(t)
        cols = assist._columns_of(d) if d else {}
        out.append({"table": t, "columns": [{"name": c, "type": ty} for c, ty in list(cols.items())[:60]],
                    **{k: v for k, v in facts.get(t, {}).items() if k != "table"},
                    "access": access_paths(ctx, t, sql) if sql else []})
    return out


WRITER_SCHEMA = {"type": "object", "properties": {"candidates": {"type": "array", "maxItems": 3, "items": {
    "type": "object", "properties": {"sql": {"type": "string"}, "setup": {"type": "array", "items": {"type": "string"}},
                                     "note": {"type": "string"}}, "required": ["sql"]}}}, "required": ["candidates"]}


def write_candidates(ctx: assist.Context, intent: str, spec: dict, tables: list[str], settings: dict, spend: dict) -> dict:
    """CodeCop's agent writes up to three SELECT statements for the intent. Budgeted: one call at most max_call_usd, and the
    session's spend so far (`spend`, kept by the MCP session) at most session_budget_usd. All figures are estimates."""
    from . import agent, budget
    est = float(settings["writer_est_usd"])
    left_session = float(settings["session_budget_usd"]) - float(spend.get("usd") or 0.0)
    cap = min(float(settings["max_call_usd"]), left_session)
    if cap <= 0 or cap < est * 0.5:
        return {"error": f"budget reached (session ${spend.get('usd', 0):.2f} of ${settings['session_budget_usd']:.2f}, est.): not asked",
                "budget": "reached", "estimate_usd": est}
    runner = agent.get_runner(None)
    if not runner.available():
        return {"error": "no agent CLI on this machine: not asked", "estimate_usd": est}
    lines = []
    for t in tables:
        d = ctx.definitions.get(t) or {}
        f = next(iter(assist.table_facts(ctx, [t])), {})
        lines.append(f"-- {t}: about {(f.get('rows') or {}).get('value', '?')} rows ({(f.get('rows') or {}).get('source', 'unknown')})\n"
                     f"{d.get('create_sql', '')}")
    prompt = ("You write PostgreSQL SELECT statements for an application. Write up to three different single SELECT statements that "
              "return exactly the data described, the cheapest you can think of for the tables below (use $1, $2 for values the "
              "application supplies). You may add one CREATE INDEX per statement in `setup` when an index would serve it. Return only "
              "the JSON asked for; do not read files.\n\n"
              f"Data needed: {intent[:2000]}\nSpec: {spec}\n\nTables:\n" + "\n\n".join(lines))
    out_dir = Path(ctx.out) / assist.DIR
    run = budget.Run(out_dir, cap, settings=budget.agent_settings(None), billing=budget.billing_mode(runner), run_id=f"assist-{assist.now()}")
    wrapped = run.wrap(runner, step="assist")
    try:
        res = wrapped.run(prompt, WRITER_SCHEMA, out_dir, model=settings["writer_model"], max_budget_usd=cap, timeout_s=600)
    except Exception as e:      # noqa: BLE001 -- the writer's failure is said; the caller's candidates are still measured
        return {"error": f"{type(e).__name__}: {str(e)[:200]}", "estimate_usd": est, "cost_usd": run.spent}
    spend["usd"] = float(spend.get("usd") or 0.0) + float(res.cost_usd or 0.0)
    got = (res.output or {}).get("candidates") or []
    return {"candidates": [c for c in got if isinstance(c, dict) and c.get("sql")][:3], "cost_usd": res.cost_usd, "model": res.model,
            "estimate_usd": est}
