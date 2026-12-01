"""The paid step of the scenarios: variants no rule can write, asked of the agent (`codecop rank --scenario-variants`).

A rule writes a variant when the change is mechanical (PREWHERE on the key predicates, an existence probe, an identity
wrapper removed, the page picked on the key first, a skip index). Some changes need judgement: a predicate whose wrapper
changes the value (`lower(col) = ?`), a time bound that has to come from somewhere (the outer query's, a bound implied by
the id), the columns a caller really uses, an aggregate carried through wide columns. Those candidates are listed here,
with the evidence that made them candidates and what is asked, and the agent proposes variants of the statement each is
bound to. The baseline stays as it is; every variant is benchmarked like any other and is a win only when the sandbox
verifies it. `--dry-run` writes the prompt and prints the estimate; nothing is spent.
"""

from __future__ import annotations

from datetime import datetime, timezone

from .agent import AgentError
from .scenarios import LABEL

BATCH = 20
ASK = {"rewrite_wrapped_predicate": "rewrite the predicate so the key column is compared bare (or through a function the key analysis "
                                    "sees through), returning the same rows",
       "add_time_bound": "add a bound on the table's time key that the statement already implies (the outer query's window, a "
                         "range derived from an id), returning the same rows; none when no bound is implied",
       "narrow_columns": "read only the columns the code uses (read the call site); same rows for the columns it uses",
       "late_materialization_aggregate": "aggregate on narrow columns and read the wide ones only for the rows of the page",
       "query_rewrite": "a rewrite that lets the key serve the filter"}


def statements_for(doc: dict, rank: dict | None, observed: dict | None) -> list[dict]:
    """One entry per bound statement with at least one change that needs the agent, not asked yet."""
    by_finding = {c["finding"]: c for c in (rank or {}).get("candidates") or []}
    by_finding.update({c["finding"]: c for c in (observed or {}).get("candidates") or []})
    by_finding.update({c["finding"]: c for c in doc.get("runnable") or []})
    out: dict[str, dict] = {}
    for c in doc.get("candidates") or []:
        f = (c.get("bench") or {}).get("finding")
        asks = [x["change"] for x in c.get("changes") or [] if x["proof"] == "needs_agent" and x["change"] in ASK]
        if not f or not asks or c.get("agent_asked") or f not in by_finding:
            continue
        b = by_finding[f]
        e = out.setdefault(f, {"finding": f, "baseline_sql": b.get("baseline_sql") or "", "tables": list(b.get("tables") or []),
                               "site": b.get("site") or {}, "items": []})
        e["items"].append({"candidate": c["id"], "fingerprint": c["fingerprint"], "scenario": c["scenario"], "asks": asks,
                           "evidence": c.get("evidence") or []})
    return list(out.values())


def estimate(statements: list[dict]) -> dict:
    from .rank import COST_PER_QUERY_USD
    n = len(statements)
    return {"statements": n, "batches": -(-n // BATCH) if n else 0, "cost_low_usd": round(n * COST_PER_QUERY_USD[0], 2),
            "cost_high_usd": round(n * COST_PER_QUERY_USD[1], 2), "findings": [s["finding"] for s in statements]}


def _evidence_line(e: dict) -> str:
    keep = {k: v for k, v in e.items() if k in ("rule", "table", "column", "functions", "time_columns", "wide_columns", "no_result_share",
                                                 "median_run_bytes", "rows_read_per_run", "rows_returned_per_run", "joined_side")}
    return ", ".join(f"{k}: {v}" for k, v in keep.items())


def prompt(statements: list[dict], definitions: list[dict], engine: str, version: str) -> str:
    from . import engines
    from .rank import _fill, load_prompt
    blocks = []
    for s in statements:
        asks = []
        for it in s["items"]:
            asks += [f"- {LABEL[it['scenario']]} ({it['candidate']}): {ASK[a]}" for a in it["asks"]]
            asks += [f"  evidence: {_evidence_line(e)}" for e in it["evidence"]]
        site = s["site"]
        blocks.append(f"### {s['finding']}\ncall site: {site.get('file') or '(none)'}:{site.get('line') or 0}\ntables: {', '.join(s['tables'])}\n"
                      + "\n".join(asks) + f"\n```sql\n{s['baseline_sql']}\n```")
    tables = "\n\n".join(f"### {d['name']}\n```sql\n{d['create_sql'].strip()}\n```" for d in definitions) or "(none)"
    return _fill(load_prompt("scenario_variants"), {"engine": engines.get(engine).label, "engine_version": version,
                                                    "tables": tables, "statements": "\n\n".join(blocks)})


PROMPT_REV = "scenario-1"      # bumped when the instructions change answers: stored answers are asked again


def answer_key(s: dict, answers, engine: str) -> str:
    """The answer store's key of one bound statement's scenario question (verdicts.Answers)."""
    import json
    from . import engines, verdicts
    from .observed import variants_schema
    schema = variants_schema()
    schema["properties"]["candidates"]["items"]["properties"]["variants"]["items"]["properties"]["kind"]["enum"] = list(engines.get(engine).variant_kinds)
    return _answer_key(s, answers, verdicts.prompt_version(PROMPT_REV, json.dumps(schema, sort_keys=True)))


def _answer_key(s: dict, answers, pv: str) -> str:
    asks = sorted({a for it in s.get("items") or [] for a in it.get("asks") or []})
    return answers.key("scenario", s.get("baseline_sql") or "", s.get("tables") or [], pv, ",".join(asks))


def ask(doc: dict, statements: list[dict], definitions: list[dict], root, runner, *, engine: str, version: str, model: str | None = None,
        max_budget_usd: float | None = None, batch_size: int | None = None, answers=None, fresh=False) -> dict:
    """Run the paid step. Changes `doc` in place: each asked candidate gets `agent_asked` and `agent_variants`; the
    ledger is `doc.agent`. Returns {asked, with_variants, cost_usd}. `answers` (verdicts.Answers): a statement answered
    before for the same changes, with the same text on the same table definitions, takes its stored answer."""
    from . import engines, verdicts
    from .agent import UsageLimitError
    from .observed import variants_schema
    import json
    schema = variants_schema()
    schema["properties"]["candidates"]["items"]["properties"]["variants"]["items"]["properties"]["kind"]["enum"] = list(engines.get(engine).variant_kinds)
    by_fp = {c["fingerprint"]: c for c in doc.get("candidates") or []}
    spent, asked, got = 0.0, 0, 0
    ledger = doc.setdefault("agent", {"calls": []})
    size = max(int(batch_size or BATCH), 1)         # `[agent] items_per_call.scenario`
    stopped = limited = False
    pv = verdicts.prompt_version(PROMPT_REV, json.dumps(schema, sort_keys=True))
    reused = 0
    if answers is not None:
        left = []
        for s in statements:
            rec = answers.get(_answer_key(s, answers, pv), fresh, ref=s["finding"], file=(s.get("site") or {}).get("file") or "")
            if rec is None:
                left.append(s)
                continue
            variants = list((rec.get("answer") or {}).get("variants") or [])
            for it in s["items"]:
                c = by_fp.get(it["fingerprint"])
                if c is not None:
                    c["agent_asked"] = True
                    c["agent_variants"] = variants
                    c["answered_before"] = True
            reused += 1
        statements = left
    for i in range(0, len(statements), size):
        batch = statements[i:i + size]
        left = None if max_budget_usd is None else max(max_budget_usd - spent, 0.0)
        if left is not None and left <= 0:
            stopped = True
            break
        names = {t for s in batch for t in s["tables"]}
        if hasattr(runner, "tell"):
            runner.tell("scenario", len(batch))
        try:
            result = runner.run(prompt(batch, [d for d in definitions if d["name"] in names], engine, version), schema, root, model=model,
                                max_budget_usd=left)
        except UsageLimitError:
            stopped = limited = True    # the agent's usage limit: what was asked so far is kept
            break
        except AgentError as e:
            if "budget" not in str(e).lower():
                raise
            stopped = True              # the run budget is reached: what was asked so far is kept
            break
        spent += float(result.cost_usd or 0)
        ledger["calls"].append({"findings": [s["finding"] for s in batch], "cost_usd": round(float(result.cost_usd or 0), 6),
                                "model": result.model, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        said = {e.get("id"): e for e in (result.output or {}).get("candidates") or []}
        for s in batch:
            variants = [v for v in (said.get(s["finding"]) or {}).get("variants") or [] if v.get("sql")][:3]
            for it in s["items"]:
                c = by_fp.get(it["fingerprint"])
                if c is None:
                    continue
                c["agent_asked"] = True
                c["agent_variants"] = [{**v, "change": v.get("change") or "agent_variant"} for v in variants]
                asked += 1
                got += bool(variants)
            if answers is not None:
                answers.put(_answer_key(s, answers, pv), {"kind": "scenario", "id": s["finding"], "model": result.model,
                                                          "answer": {"variants": [{**v, "change": v.get("change") or "agent_variant"} for v in variants]}},
                            save=False)
        if answers is not None:
            answers.save()
    ledger["cost_total_usd"] = round(sum(x["cost_usd"] for x in ledger["calls"]), 4)
    return {"asked": asked, "with_variants": got, "cost_usd": round(spent, 4), "stopped_by_budget": stopped and not limited,
            "stopped_by_limit": limited, "answered_before": reused}
