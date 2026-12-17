"""A changed query measured through the assist (the ask record is the evidence), with no scan before it.

The assist reads an out dir a scan wrote. Here a small one is made for the one statement: only its tables, built from
the repository's own definitions (baseline.extend on an inventory holding just that statement, the same no-agent pass a
scan uses), a `schema only` data profile, and the statement with typed parameters. `assist_serve.serve` then starts the
sandbox, answers the one ask and stops (as verify-one does). It lives in the state dir: prove/sandbox/<engine>/.

  an edited statement   the base's statement is the original, the change's statement the candidate (with the change's new
                        indexes on its tables): same rows, reads no more
  a new statement       the statement with CodeCop's rule candidates: `reads no more` holds when no cheaper form that
                        returns the same rows is found
  a new index           a statement on the table with the index as the candidate: its insert cost
When a table has no definition in the files read, or the statement has no text to run, the answer says so.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import tempfile
import time
from pathlib import Path

from . import store

ENGINES = ("postgres", "clickhouse", "sqlite")
CAN_DO = ["fix what is named and run this again", "or record a blocker with the reason"]


def _cannot(states: list[str], why: str, can_do: list[str] | None = None) -> list[dict]:
    return [{"cannot": {"state": s, "why": why, "can_do": can_do or CAN_DO}} for s in states]


def _candidate(inv: dict, site: dict, engine: str, config: dict) -> tuple[dict | None, dict | None, dict | None, str]:
    """(rank, profile, candidate, why not) of one statement: its tables' definitions from the repository and the
    statement as the sandbox runs it."""
    from .. import baseline, profile as profile_mod
    sub = {**inv, "call_sites": [dict(site)]}
    rank, prof, doc = baseline.extend(None, None, sub, engine, None, config.get("baseline"))
    cand = next(iter((rank or {}).get("candidates") or []), None)
    if cand is None:
        e = next(iter(doc.get("statements") or []), {})
        skipped = next(iter((doc.get("skipped") or {}).values()), "")
        why = e.get("detail") or str(e.get("reason") or skipped or "the statement is not one the sandbox runs").replace("_", " ")
        if e.get("tables") and e.get("reason") == "table_not_pulled":
            why = f"no definition of {', '.join(e['tables'][:4])} in the files read (the schema, models and migrations under [prove] schema_globs)"
        return None, None, None, why
    try:
        profile_mod.rule_fixtures(prof, rank)
    except Exception:       # noqa: BLE001 -- without fixtures the parameters may match no row; the ask says so
        pass
    return rank, prof, cand, ""


def _norm_ix(table: str, cols: str) -> tuple:
    clean = lambda t: re.sub(r'[\s"`]+', "", str(t)).lower()       # noqa: E731
    return clean(table).split(".")[-1], clean(cols)


def _without(rank: dict, indexes: list[dict]) -> None:
    """The change's new indexes taken out of the table definitions: the sandbox builds the tables as they were, and the
    index is the candidate measured on top (its insert cost is the difference)."""
    from . import items as IT
    drop = {_norm_ix(ix["table"], ix["columns"]) for ix in indexes}
    for d in rank.get("table_definitions") or []:
        parts = [x for x in re.split(r";\s*\n", d.get("create_sql") or "")]
        kept = []
        for x in parts:
            m = IT.CREATE_INDEX.search(x)
            if m and _norm_ix(m.group(3), m.group(4)) in drop:
                continue
            kept.append(x)
        if len(kept) != len(parts):
            d["create_sql"] = ";\n".join(kept)


def _write(out: Path, engine: str, rank: dict, prof: dict, cand: dict, inv: dict) -> None:
    out.mkdir(parents=True, exist_ok=True)
    tables = [t for t in prof.get("tables") or [] if isinstance(t, dict)]
    finding = {k: v for k, v in cand.items() if not k.startswith("_")}
    (out / "findings.json").write_text(json.dumps({
        "schema_version": 1, "engine": engine, "engine_version": "", "generated_at": store.now(),
        "table_definitions": rank.get("table_definitions") or [], "profile": tables, "findings": [{**finding, "kind": "query"}],
        "data": {"label": "generated from the repository's table definitions (no scan)"}, "limits": []}, default=str))
    rows = {t["name"]: int(t.get("rows") or 0) for t in tables}
    (out / "bench.json").write_text(json.dumps({
        "engine": engine, "max_rows": max(list(rows.values()) + [1]),
        "scales": [{"fraction": 1.0, "tables": [{"name": n, "ok": True, "rows": r, "target_rows": r} for n, r in rows.items()]}]}))
    (out / "inventory.json").write_text(json.dumps({"repo": inv.get("repo") or {}, "generated_at": inv.get("generated_at"), "tables": inv.get("tables") or [],
                                                   "call_sites": []}, default=str))


def _ask(out: Path, root: Path, sql: str, candidates: list[dict], rules: bool, tables: list[str], st: dict) -> dict | None:
    """One check ask answered by `assist_serve.serve` in this process: the sandbox starts, loads the tables, measures, stops."""
    from .. import assist, assist_serve
    from ..verifyone import _toml
    from . import config_of
    ask_id = assist.new_id()
    inbox = out / assist.DIR / assist_serve.INBOX
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / f"{ask_id}.json").write_text(json.dumps({"id": ask_id, "kind": "check", "inputs": {"sql": sql, "at": "", "candidates": candidates, "effort": "quick"}}))
    given = {k: v for k, v in config_of(root).items() if k in ("assist", "bench", "blockers", "baseline") and isinstance(v, dict)}
    given["assist"] = {**(given.get("assist") or {}), "enabled": True, "rule_candidates": rules, "sandbox_idle_s": 0, "sandbox_warm": "on_demand",
                       "sandbox_start_timeout_s": int(st["measure_timeout_s"]), **({"sandbox_tables": tables} if tables else {})}
    given["assist"].pop("real_db", None)        # never a real database from here
    fd, name = tempfile.mkstemp(prefix="codecop-prove-", suffix=".toml")
    with os.fdopen(fd, "w") as fh:
        fh.write(_toml(given))
    old = os.environ.get("CODECOP_CONFIG")
    os.environ["CODECOP_CONFIG"] = name
    log = io.StringIO()
    try:
        with contextlib.redirect_stdout(log):
            assist_serve.serve(out)
    finally:
        if old is None:
            os.environ.pop("CODECOP_CONFIG", None)
        else:
            os.environ["CODECOP_CONFIG"] = old
        Path(name).unlink(missing_ok=True)
        try:
            (out / "serve.log").write_text(log.getvalue()[-200_000:])
        except OSError:
            pass
    return assist.load(out, ask_id)


def _comparison(rec: dict, candidate: dict) -> dict:
    """Only SELECT base vs head measurements. Never store rows, SQL or raw plans here."""
    baseline = (rec.get("evidence") or {}).get("baseline") or {}
    return store.rules.clean_comparison({
        "same_rows": candidate.get("same_rows"),
        "rows_read_before": baseline.get("rows_read"), "rows_read_after": candidate.get("rows_read"),
        "rows_returned_before": baseline.get("rows_returned"), "rows_returned_after": candidate.get("rows_returned"),
    })


def _pct(c: dict, rec: dict | None = None) -> str:
    """`rows read -99.2%, 3,000,000 -> 24,600 rows` of one measured candidate against the original."""
    r = c.get("rows_read_ratio")
    words = []
    if isinstance(r, (int, float)):
        words.append((f"rows read x{r:,.0f}" if r >= 100 else f"rows read x{r:.3g}") if r > 1 else "rows read the same" if r == 1 else f"rows read -{(1 - r) * 100:.1f}%")
    before = (((rec or {}).get("evidence") or {}).get("baseline") or {}).get("rows_read")
    after = c.get("rows_read")
    if isinstance(before, (int, float)) and isinstance(after, (int, float)):
        words.append(f"{int(before):,} -> {int(after):,} rows")
    return ", ".join(words)


def _reads(rec: dict) -> str:
    b = ((rec.get("evidence") or {}).get("baseline") or {})
    if b.get("rows_read") is None:
        return "measured"
    return f"read {int(b['rows_read']):,} rows" + (f" of {int(b['table_rows']):,}" if b.get("table_rows") else "") + \
        (f", returned {int(b['rows_returned']):,}" if b.get("rows_returned") is not None else "") + \
        (f" (run on {b['values']}: the values first given matched no row)" if b.get("values") else "")


def _insert_words(c: dict, v: dict) -> str:
    ic = c.get("insert_cost") or {}
    cost = v.get("cost") if isinstance(v.get("cost"), dict) else {}
    if cost.get("detail"):
        return str(cost["detail"])
    if ic.get("measured") and ic.get("time_ratio"):
        return f"inserts take {ic['time_ratio']:.3g}x the time"
    return str(ic.get("reason") or "").replace("_", " ")


def prove_query(root: Path, it: dict, states: list[str], found: dict, st: dict, config: dict) -> list[dict]:
    from .. import assist
    ref = found["ctx"]["sites"].get(it["id"]) or {}
    inv = found["ctx"].get("inventory")
    if inv is None:
        return _cannot(states, "the statement was not read (discovery stopped)")
    if ref.get("index"):
        return _index(root, it, states, ref["index"], inv, st, config)
    site, was = ref.get("site") or {}, ref.get("was")
    engine = site.get("engine") or ""
    if site.get("statement") != "select":
        return _cannot(states, f"the sandbox check measures reads (SELECT); this statement {('is an ' + site.get('statement')) if site.get('statement') else 'is a write'}, "
                               "and a write's cost is measured by the full repo scan", ["record a blocker with the reason, or leave it for the scan"])
    if engine not in ENGINES:
        return _cannot(states, f"the statement's engine is {engine or 'not known'}; the sandbox measures PostgreSQL, ClickHouse and SQLite",
                       ["name the engine ([discover] default_engine in codecop.toml) and run this again", "or record a blocker with the reason"])
    rank, prof, head, why = _candidate(inv, site, engine, config)
    if head is None:
        return _cannot(states, f"the statement cannot be run in the sandbox yet: {why}")
    candidates: list[dict] = []
    orig = head
    if was:
        rank_b, prof_b, base_c, why_b = _candidate(inv, {**was, "file": site.get("file")}, engine, config)
        if base_c is None:
            return _cannot(states, f"the statement as the base has it cannot be run in the sandbox: {why_b}")
        have = {d["name"] for d in rank_b.get("table_definitions") or []}
        rank_b["table_definitions"] = list(rank_b.get("table_definitions") or []) + [d for d in rank["table_definitions"] if d["name"] not in have]
        seen = {t["name"] for t in prof_b.get("tables") or []}
        prof_b["tables"] = list(prof_b.get("tables") or []) + [t for t in prof.get("tables") or [] if t["name"] not in seen]
        setup = [x["index"]["ddl"] for x in found["ctx"]["sites"].values() if x.get("index") and
                 x["index"]["table"].lower() in {str(t).split(".")[-1].strip('"').lower() for t in head.get("tables") or []}]
        candidates = [{"sql": head["baseline_sql"], **({"setup": setup} if setup else {}), "note": "the statement as the change has it"}]
        rank, prof, orig = rank_b, prof_b, base_c
        _without(rank, [x["index"] for x in found["ctx"]["sites"].values() if x.get("index")])
    out = store._ready(root) / "sandbox" / engine
    _write(out, engine, rank, prof, orig, inv)
    t0 = time.monotonic()
    rec = _ask(out, root, orig["baseline_sql"], candidates, rules=not was, tables=[], st=st)
    took = round(time.monotonic() - t0, 1)
    if not rec or rec.get("status") != "done":
        return _cannot(states, f"the measurement did not finish: {(rec or {}).get('error') or _sandbox_error(out)}",
                       ["check that podman or docker runs on this machine (`codecop sandbox status`), then run this again", "or record a blocker"])
    v = rec.get("verdict") or {}
    state_word = assist.STATE_WORDS.get(v.get("state") or "", v.get("state") or "")
    ev = {"ask": rec["id"], "ask_path": str(assist.path_of(out, rec["id"])), "verdict": {"state": v.get("state"), "reason": v.get("reason")}, "seconds": took}
    cands = rec.get("candidates") or []
    if v.get("state") == "could_not_be_judged" or (was and not cands):
        why = rec.get("verdict_detail") or next((c.get("why") for c in cands if c.get("why")), "") or str(v.get("reason") or "").replace("_", " ")
        return _cannot(states, f"{state_word or 'Could not be judged'} ({rec['id']}): {why}")
    res = []
    if was:
        c = cands[0]
        same = c.get("same_rows")
        if not c.get("rows_returned") and c.get("rows_returned") is not None:
            # the changed statement matched no row of the generated data: what it reads there says nothing
            return _cannot(states, f"the changed statement returned no rows in the sandbox ({rec['id']}): its parameter values match none of the "
                                   "generated rows, so neither its rows nor what it reads is judged",
                           ["the full repo scan or a pull request check measures it with data fitted to the statement", "or record a blocker with the reason"])
        if comparison := _comparison(rec, c):
            ev["comparison"] = comparison
        other = c.get("verdict") == "rejected" or same is False
        ic = c.get("insert_cost") or {}
        costly = bool(ic.get("measured")) and (ic.get("within") is not True or bool(ic.get("near_limit")))   # the change's index costs inserts
        for s in states:
            if s == "same rows":
                if not other and same is not True:
                    res.extend(_cannot([s], f"the sandbox did not establish that the results match ({rec['id']})"))
                    continue
                res.append({"state": s, "basis": "shown", "outcome": "does_not_hold" if other else "holds", "evidence": ev,
                            "result": (f"returns other rows than the base's statement ({c.get('state') or c.get('why') or 'rows differ'})" if other
                                       else "same rows as the base's statement" + (f" ({c['compared']})" if c.get("compared") else ""))})
            else:
                ratio = c.get("rows_read_ratio")
                if other and not isinstance(ratio, (int, float)):
                    res.append({"cannot": {"state": s, "why": f"the statement returns other rows than before ({rec['id']}) and what it reads was not measured",
                                           "can_do": ["if other rows are what the change is for, record a blocker saying so", "else fix the statement and run this again"]}})
                elif other:
                    res.append({"state": s, "basis": "shown", "outcome": "does_not_hold" if ratio > 1 else "holds", "evidence": ev,
                                "result": ("reads more than the base's statement: " if ratio > 1 else "reads no more than the base's statement: ")
                                + _pct(c, rec) + " (it returns other rows)"})
                elif v.get("state") == "trade_off" or costly:
                    res.append({"state": s, "basis": "shown", "outcome": "trade_off", "evidence": ev,
                                "result": f"{state_word}: {_pct(c, rec)}; {_insert_words(c, v)}".strip("; ")})
                elif c.get("verdict") == "slower":
                    res.append({"state": s, "basis": "shown", "outcome": "does_not_hold", "evidence": ev, "result": f"reads more than before: {_pct(c, rec) or c.get('why') or c.get('state')}"})
                else:
                    res.append({"state": s, "basis": "shown", "evidence": ev,
                                "result": f"{state_word}: {_pct(c, rec)}" if v.get("state") in ("verified_better", "index_to_add") else
                                f"reads no more than before by the sandbox's rule ({_pct(c, rec) or c.get('state') or 'no less, no more'})"})
        return res
    s = states[0]
    best = next((c for c in cands if c.get("verdict") in ("better", "verified_better", "win") or c.get("is_best")), cands[0] if cands else {})
    if v.get("state") == "nothing_to_gain":
        ev = {**ev, "compared": len(cands)}      # 0: no other form was measured (store.words_of says so)
        return [{"state": s, "basis": "shown", "evidence": ev,
                 "result": f"{state_word}: {_reads(rec)}; " + (f"none of {len(cands)} other form{'s' if len(cands) != 1 else ''} measured reads less with the same rows"
                                                                 if cands else "the rules found no other form to measure")}]
    if v.get("state") == "trade_off":
        return [{"state": s, "basis": "shown", "outcome": "trade_off", "evidence": ev,
                 "result": f"{state_word}: {best.get('from') or 'a candidate'} {_pct(best, rec)}; {_insert_words(best, v)}".strip("; ")}]
    better = [c for c in cands if c.get("verdict") in ("better", "verified_better", "win") or c.get("is_best")]
    if not better:
        # no other form was proposed or none read less with the same rows: nothing says this statement needs a fix
        why = str(v.get("reason") or "").replace("_", " ")
        return [{"state": s, "basis": "shown", "evidence": {**ev, "compared": len(cands)},
                 "result": f"{_reads(rec)}; " + (f"none of {len(cands)} other form{'s' if len(cands) != 1 else ''} measured reads less with the same rows"
                                                 if cands else "the rules found no other form to measure") + (f" ({why})" if why else "")}]
    return [{"state": s, "basis": "shown", "outcome": "does_not_hold", "evidence": ev,
             "result": f"{state_word}: {best.get('from') or 'another form'} returns the same rows and reads less ({_pct(best, rec) or best.get('why') or ''})".replace(" ()", "")}]


def insert_row(state: str, ic: dict, v: dict, ev: dict) -> dict:
    """The row of a measured insert cost. Shown only when the measurement is inside the insert-cost rule and not near its
    limit; over or near it (or a verdict of trade-off) is a trade-off with its cost, never Shown."""
    ratio = f"inserts take {ic['time_ratio']:.3g}x the time" if ic.get("time_ratio") else "insert cost measured"
    rng = ic.get("time_range") or []
    if len(rng) == 2:
        ratio += f" ({rng[0]:.3g} to {rng[1]:.3g} across rounds)"
    if ic.get("storage_ratio"):
        ratio += f", {ic['storage_ratio']:.3g}x the storage"
    if ic.get("within") is True and not ic.get("near_limit") and v.get("state") != "trade_off":
        return {"state": state, "basis": "shown", "evidence": ev, "result": f"{ratio}: inside the insert-cost rule"}
    return {"state": state, "basis": "shown", "outcome": "trade_off", "evidence": ev,
            "result": f"{ratio}: " + ("near the insert-cost limit" if ic.get("within") else "over the insert-cost limit") + ", not a win"}


def _sandbox_error(out: Path) -> str:
    try:
        stt = json.loads((out / "assist" / "sandbox.json").read_text())
    except (OSError, ValueError):
        return "the sandbox did not start"
    return str(stt.get("error") or stt.get("stopped_reason") or stt.get("state") or "the sandbox did not start")[:300]


def _index(root: Path, it: dict, states: list[str], ix: dict, inv: dict, st: dict, config: dict) -> list[dict]:
    """A new index's insert cost: a statement on the table (one the files read hold, else a lookup on the index's first
    column) with the index as the candidate."""
    from .. import assist
    table = ix["table"].lower()
    short = lambda t: str(t).split(".")[-1].strip('"`').lower()     # noqa: E731
    first = re.split(r"[\s,(]+", ix["columns"].strip())[0].strip('"`')
    sites = [s for s in inv.get("call_sites") or [] if s.get("statement") == "select" and table in {short(t) for t in s.get("tables") or []}
             and s.get("engine") in ENGINES and not s.get("is_test")]
    sites = [s for s in sites if re.search(rf"\b{re.escape(first)}\b", s.get("sql") or "", re.I)]
    sites.sort(key=lambda s: (len(s.get("tables") or []), len(s.get("sql") or "")))
    why = (f"no statement in the files read uses {ix['table']}.{first}, the index's first column, so there is nothing to "
           "measure the index under")
    for site in sites[:5]:
        rank, prof, cand, why = _candidate(inv, site, site["engine"], config)
        if cand is None:
            continue
        out = store._ready(root) / "sandbox" / site["engine"]
        _without(rank, [ix])
        _write(out, site["engine"], rank, prof, cand, inv)
        t0 = time.monotonic()
        rec = _ask(out, root, cand["baseline_sql"], [{"sql": cand["baseline_sql"], "setup": [ix["ddl"]], "note": "the change's new index"}],
                   rules=False, tables=[], st=st)
        if not rec or rec.get("status") != "done":
            return _cannot(states, f"the measurement did not finish: {(rec or {}).get('error') or _sandbox_error(out)}")
        v = rec.get("verdict") or {}
        c = next(iter(rec.get("candidates") or []), {})
        ic = c.get("insert_cost") or {}
        ev = {"ask": rec["id"], "ask_path": str(assist.path_of(out, rec["id"])), "verdict": {"state": v.get("state"), "reason": v.get("reason")},
              "seconds": round(time.monotonic() - t0, 1), "under": f"{site.get('file')}:{site.get('line')}"}
        word = assist.STATE_WORDS.get(v.get("state") or "", "")
        if not ic.get("measured"):
            reason = str(ic.get("reason") or "").replace("_", " ")
            return _cannot(states, f"CodeCop could not measure the index's insert cost ({rec['id']})" + (f": {reason}" if reason else ""))
        return [insert_row(states[0], ic, v, ev)]
    return _cannot(states, why, ["add or change the statement that uses the index in this change and run this again", "or record a blocker with the reason"])
