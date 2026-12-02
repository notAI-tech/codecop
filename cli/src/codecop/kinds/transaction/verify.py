"""The transaction kind's verifier: each candidate's scenario, run before and with the fix by CodeCop's own sessions in the
sandbox, judged on counts and throughput ratios, written as a finding with its proof, lanes, worker curve, invariant and
assumptions. Correctness first (a wrong result is the stronger claim), then speed, up to `max_scenarios`."""

from __future__ import annotations

import json
import time
import traceback
from pathlib import Path

from .. import finding, outcome, proof
from ..pipeline import origin_of
from . import PG_ONLY, SQLITE_ONLY, TITLES, plan, scenarios
from .measure import OverTime, judge, measure, outcome_of, proof_of
from .schedule import SqliteDb

ORDER = {"poll_then_mark": 0, "read_modify_write": 1, "lock_order": 2, "sqlite_deferred_begin": 3, "sqlite_no_wal_timeout": 4,
         "queue_claim": 5, "call_in_transaction": 6, "fk_without_index": 7, "row_lock_order": 8}


def engine_for(c: dict) -> str:
    code, eng = c["scenario"], (c.get("engine") or "").lower()
    if code in SQLITE_ONLY:
        return "sqlite"
    if code in PG_ONLY:
        return "postgres" if eng in ("", "postgres") else eng
    return eng or "postgres"


def verify_all(kind, ctx, cands: list[dict]) -> list[dict]:
    cfg = kind.cfg(ctx)
    inventory = ctx.inventory or {}
    from .rules import load_catalog
    catalog = load_catalog(ctx.out_dir, ctx.settings)
    production = _production(ctx.out_dir)
    queries = {q.get("id"): q for q in inventory.get("call_sites") or [] if isinstance(q, dict)}
    # a schedule on modelled statements is shown, never judged (run_one): every schedule that can be judged runs first
    # (correctness first) under the kind's time bound (`max_seconds`); the modelled ones and the modelled fallback of a
    # repository statement that did not replay run after them, within `modelled_seconds` (and the bound)
    modelled = {id(c): _modelled_only(c, inventory, catalog, cfg) for c in cands}
    order_key = lambda c: (ORDER.get(c["scenario"], 9), c.get("file") or "", c.get("line") or 0)     # noqa: E731
    queue = [(c, False) for c in sorted([c for c in cands if not modelled[id(c)]], key=order_key)] + \
            [(c, True) for c in sorted([c for c in cands if modelled[id(c)]], key=order_key)]
    max_s = float(cfg.get("max_seconds") or 0)
    cfg = {**cfg, "until": time.monotonic() + max_s if max_s > 0 else None}
    cfg_m = None            # the modelled phase's bound, set when it begins
    out, ran = [], 0
    sandbox = None
    sandbox_why: dict = {"sandbox": "did not start"}
    deferred: list[dict] = []       # repository statements that did not replay: their modelled form, in the modelled phase
    try:
        i = 0
        while i < len(queue) or deferred:
            if i >= len(queue):
                queue += [(c, True) for c in deferred]
                deferred = []
            c, late = queue[i]
            i += 1
            if late and cfg_m is None:
                until = time.monotonic() + float(cfg.get("modelled_seconds") or 0)
                cfg_m = {**cfg, "until": min(until, cfg["until"]) if cfg.get("until") is not None else until, "cut_at_until": True}
            f = None
            answer = ctx.answer(kind._key(ctx, c)) if c.get("ask") else None
            if c.get("ask") and answer is None:
                f = _plain(kind, c, "not_judged", "not_asked", source="claimed")
            elif answer is not None and (answer.get("scenario") == "none" or answer.get("concurrent") is False):
                f = _plain(kind, c, "nothing_to_gain", "transaction.already_safe", source="claimed",
                           evidence={"agent": (answer.get("why") or "")[:200]})
            else:
                if answer and answer.get("scenario") in scenarios.CODES:
                    c["scenario"] = answer["scenario"]
                eng = engine_for(c)
                again = "_replay_why" in c        # its first pass counted already
                if eng not in ("postgres", "sqlite"):
                    f = _plain(kind, c, "not_judged", "transaction.engine_not_supported", source="claimed", evidence={"engine": eng})
                elif not cfg["sandbox"]:
                    f = _plain(kind, c, "not_judged", "sandbox_could_not_run", source="claimed", evidence={"sandbox": "off"})
                elif not again and ran >= int(cfg["max_scenarios"]):
                    f = _plain(kind, c, "not_judged", "transaction.not_run", source="claimed", evidence={"max_scenarios": int(cfg["max_scenarios"])})
                elif eng == "postgres" and sandbox is False:
                    f = _plain(kind, c, "not_judged", "sandbox_could_not_run", source="claimed", evidence=dict(sandbox_why))
                else:
                    c["engine"] = eng
                    if eng == "postgres" and sandbox is None:
                        from .sandbox import PgSandbox
                        sandbox = PgSandbox(cfg, log=ctx.say)
                        ctx.say(f"transaction: starting a PostgreSQL {cfg['pg_version']} sandbox")
                        try:
                            sandbox.start()
                        except Exception as e:      # noqa: BLE001 -- no container runtime: these candidates stay not judged
                            from .sandbox import DriverMissing
                            not_run = isinstance(e, DriverMissing)
                            ctx.say(f"transaction: the PostgreSQL sandbox {'was not run' if not_run else 'did not start'} ({str(e)[:160]})")
                            sandbox = False
                            sandbox_why = {"sandbox": "not run" if not_run else "did not start", "why": str(e)[:200],
                                           **({"next_step": "pip install 'codecop[postgres]'"} if not_run else {})}
                            out.append(_origin_and(_plain(kind, c, "not_judged", "sandbox_could_not_run", source="claimed",
                                                          evidence=dict(sandbox_why)), c, queries, production))
                            continue
                    if not again:
                        ran += 1
                    f = _bounded(kind, ctx, c, cfg_m if late else cfg, inventory, catalog, sandbox, answer,
                                 fallback="only" if again else late)
                    if f is None:
                        deferred.append(c)
                        continue
            if f is None:
                continue
            _origin(f, c, queries)
            _production_facts(f, c, production)
            out.append(f)
    finally:
        if sandbox:
            sandbox.stop()
    return out


def _origin_and(f: dict, c: dict, queries: dict, production: dict | None) -> dict:
    _origin(f, c, queries)
    _production_facts(f, c, production)
    return f


def _modelled_only(c: dict, inventory: dict, catalog: dict | None, cfg: dict) -> bool:
    """Whether the candidate's schedule can only run on modelled statements (never judged)."""
    try:
        return plan.facts_for(c, inventory, catalog, cfg).get("statements") == "modelled"
    except Exception:       # noqa: BLE001 -- run_one says why it cannot be built
        return False


def _bounded(kind, ctx, c: dict, cfg: dict, inventory: dict, catalog: dict | None, sandbox, answer: dict | None,
             fallback) -> dict | None:
    """run_one under the kind's time bound: a schedule the bound did not leave time for is not judged and says so."""
    if cfg.get("until") is not None and time.monotonic() >= float(cfg["until"]):
        return _over_time(kind, c, cfg)
    try:
        return run_one(kind, ctx, c, cfg, inventory, catalog, sandbox, answer, fallback=fallback)
    except OverTime:
        return _over_time(kind, c, cfg)


def _over_time(kind, c: dict, cfg: dict) -> dict:
    return _plain(kind, c, "not_judged", "transaction.not_run", source="claimed",
                  evidence={"max_seconds": float(cfg.get("max_seconds") or 0), "time_bound": "reached"})


def run_one(kind, ctx, c: dict, cfg: dict, inventory: dict, catalog: dict | None, sandbox, answer: dict | None,
            fallback: bool | str = True) -> dict | None:
    """The candidate's finding. With `fallback` False, None when its repository statements did not replay and only the
    modelled form is left (the caller runs that later, after every schedule that can be judged); "only": that later run,
    the repository statements not measured again."""
    code = c["scenario"]
    try:
        facts = plan.facts_for(c, inventory, catalog, cfg)
        scn = scenarios.build(code, facts)
    except Exception as e:      # noqa: BLE001
        return _plain(kind, c, "not_judged", "transaction.not_replayable", source="claimed", evidence={"error": type(e).__name__, "why": str(e)[:160]})
    reuse_key = _modelled_key(c, facts, cfg, sandbox) if facts.get("statements") == "modelled" else None
    if reuse_key:
        kept = _modelled_kept(ctx, reuse_key)
        if kept is not None:
            ctx.say(f"transaction: {code} at {c.get('file')}:{c.get('line')} (modelled statements): shown as measured by an earlier "
                    "scan with the same schedule, settings and server (not run again)")
            return kept
    if fallback == "only" and facts.get("statements") == "extracted":
        m, why = None, c.get("_replay_why") or ""      # measured in the first pass: it did not replay
    else:
        m, why = _measure(ctx, c, scn, cfg, sandbox)
    if m is None and code == "fk_without_index" and c.get("delete_sql"):
        # the repository's delete did not run on the modelled parent: the schema's own key with a plain keyed delete
        facts = plan.facts_for({**c, "delete_sql": None}, inventory, catalog, cfg)
        facts["fallback"] = f"the repository's delete did not replay: {why}"[:160]
        scn = scenarios.build(code, facts)
        m, why = _measure(ctx, c, scn, cfg, sandbox)
    elif m is None and facts.get("statements") == "extracted" and not fallback:
        c["_replay_why"] = why
        return None
    elif m is None and facts.get("statements") == "extracted":
        # the repository's statements did not replay (a constraint the generated rows break, a statement the sandbox
        # refuses): the same shape on modelled statements, said so on the finding
        facts = {**{k: v for k, v in facts.items() if k in ("engine", "sessions", "think_ms", "operations", "hot_rows", "items", "batch")},
                 **plan._modelled(c, scn.engine), "statements": "modelled", "fallback": f"the extracted statements did not replay: {why}"[:160]}
        scn = scenarios.build(code, facts)
        m, why = _measure(ctx, c, scn, cfg, sandbox)
    if m is None:
        return _plain(kind, c, "not_judged", "sandbox_could_not_run", source="claimed", evidence={"why": why[:160], "statements": facts.get("statements")})
    v = judge(scn, m)
    if scn.statements == "modelled" and v["state"] in ("fixed", "blocked"):
        # a model of the shape, not the repository's statements: shown, never a verdict about this code
        v = {**v, "state": "not_judged", "reason": "transaction.not_replayable",
             "evidence": {**(v.get("evidence") or {}), "modelled_state": v["state"], "fallback": (facts.get("fallback") or "")[:160]}}
    fk = c.get("fk") or {}
    if code == "fk_without_index" and v["state"] == "fixed" and fk.get("parent_deletes") == 0:
        v = {**v, "state": "nothing_to_gain", "reason": "transaction.rarely_runs",
             "evidence": {**(v.get("evidence") or {}), "parent_deletes": 0, "source": "catalog"}}
    elif code == "fk_without_index" and v["state"] == "fixed" and fk.get("source") != "catalog":
        # the gain grows with the child table and matters as often as parents are deleted: neither is known without a
        # catalog, so the measured ratio is shown and the verdict waits on a production fact
        v = {**v, "state": "not_judged", "reason": "needs_production_fact",
             "evidence": {**(v.get("evidence") or {}), "child_rows_modelled": facts.get("children"), "needs": "child rows and parent deletes"}}
    rt = {"engine": "postgresql" if scn.engine == "postgres" else "sqlite",
          "version": sandbox.version if scn.engine == "postgres" else __import__("sqlite3").sqlite_version,
          "settings": sandbox.server_settings if scn.engine == "postgres" else
          {f"before {k}": val for k, val in (scn.db_settings.get("before") or {"journal_mode": "wal", "busy_timeout_ms": 5000}).items()}
          | ({f"after {k}": val for k, val in scn.db_settings["after"].items()} if scn.db_settings.get("after") != scn.db_settings.get("before") else {})}
    p = proof_of(scn, m, v, rt, inputs={"family": f"generated rows, {scn.statements} statements", "typical": scn.compared[:60],
                                        "observed": "not measured in production"})
    o = outcome_of(v)
    if answer and answer.get("why"):
        o["evidence"]["agent"] = answer["why"][:200]
    fix = dict(scn.fix)
    if answer and answer.get("fix_after"):
        fix = {"change": fix.get("change", ""), "before": answer.get("fix_before") or fix.get("before", ""), "after": answer["fix_after"]}
    if v["variant"] == "after_lock":
        fix = {"change": "select_for_update", "before": scn.fix.get("before", ""), "after": "BEGIN\n-- read with FOR UPDATE, compute, write\nCOMMIT"}
    harm = scn.harm
    if m.get("cut_by_bound"):
        o["evidence"]["runs_cut"] = "the modelled schedules' time share (modelled_seconds) ended before every run was made"
    if m.get("sessions_cut"):
        o["evidence"]["sessions_cut"] = (f"{m['sessions_cut']} session(s) were still running when a run's time ran out: they were stopped "
                                         "and their unfinished work is not counted in that run's numbers")
    out = finding(kind.name, id=c["id"], title=title(c, scn), site=_site(c), outcome=o, proof=p, harm=harm,
                   severity="high" if o["state"] == "fixed" and harm != "speed" else "medium" if o["state"] == "fixed" else "low",
                   confidence="high" if scn.statements == "extracted" else "medium",
                   summary=(c.get("why") or "")[:300], fix=fix,
                   extra={"scenario": code, "engine": scn.engine, "tables": [t for t in c.get("tables") or [] if t][:6],
                          "shape": shape_of(c), "lanes": m.get("lanes") or {}, "workers": workers_of(scn, m),
                          "invariant": (answer or {}).get("invariant") or scn.invariant, "assumptions": assumptions(c, scn, m, facts),
                          "tradeoff": scn.tradeoff, "statements": scn.statements})
    if reuse_key and scn.statements == "modelled" and o.get("state") == "not_judged":
        _modelled_keep(ctx, reuse_key, out)
    return out


# A schedule on modelled statements is shown, never judged: what it shows depends only on the schedule (its facts), the
# kind's settings and the server, not on the repository's data. An earlier scan of the same out dir that ran the same
# schedule is shown again instead of spending modelled_seconds on it once more (marked `reused_measurement`).
MODELLED_FILE = "transaction-modelled.json"
SCHEDULE_VERSION = "2"      # bumped when the harness measures a schedule differently: every kept result is run again
_SCHEDULE_SETTINGS = ("runs", "sessions", "poll_sessions", "operations", "think_ms", "call_ms", "work_ms", "hot_rows", "items", "batch",
                      "workers", "min_gain", "parents", "children", "lock_rows", "list_size", "lock_rows_many", "timeout_s",
                      "modelled_seconds", "sample_ms", "pg_version", "memory", "shared_buffers", "deadlock_timeout")


def _modelled_key(c: dict, facts: dict, cfg: dict, sandbox) -> str:
    import hashlib
    from ... import __version__
    try:
        text = json.dumps([c.get("scenario"), facts, {k: cfg.get(k) for k in _SCHEDULE_SETTINGS},
                           getattr(sandbox, "version", "") if sandbox else "", __version__, SCHEDULE_VERSION], sort_keys=True, default=str)
    except (TypeError, ValueError):
        return ""
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def _modelled_path(ctx) -> Path | None:
    return Path(ctx.out_dir) / "kinds" / MODELLED_FILE if getattr(ctx, "out_dir", None) else None


def _modelled_kept(ctx, key: str) -> dict | None:
    p = _modelled_path(ctx)
    try:
        got = (json.loads(p.read_text()).get("schedules") or {}).get(key) if p and p.exists() else None
    except (OSError, ValueError):
        return None
    if not isinstance(got, dict) or not isinstance(got.get("finding"), dict):
        return None
    f = json.loads(json.dumps(got["finding"]))
    ((f.get("outcome") or {}).setdefault("evidence", {}))["reused_measurement"] = {"measured_at": got.get("at"), "key": key}
    return f


def _modelled_keep(ctx, key: str, f: dict) -> None:
    p = _modelled_path(ctx)
    if p is None:
        return
    try:
        doc = json.loads(p.read_text()) if p.exists() else {}
    except (OSError, ValueError):
        doc = {}
    doc.setdefault("schedules", {})[key] = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "finding": f}
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(doc, default=str))
    except OSError:
        pass


def _measure(ctx, c: dict, scn, cfg: dict, sandbox) -> tuple[dict | None, str]:
    """(the measurement, '') or (None, why it could not run): an exception, or a replay that did nothing (the poll found
    no rows, every operation failed on an error no contention explains)."""
    db = None
    try:
        if scn.engine == "postgres":
            db = sandbox.database()

            def make_db(_settings, db=db):
                return db
        else:
            def make_db(st):
                return SqliteDb(**(st or {"journal_mode": "wal", "busy_timeout_ms": 5000}))
        ctx.say(f"transaction: {scn.code} at {c.get('file')}:{c.get('line')} ({scn.statements} statements)")
        m = measure(scn, make_db, cfg, log=ctx.say)
    except OverTime:
        raise
    except Exception as e:      # noqa: BLE001
        ctx.say(f"transaction: {scn.code} at {c.get('file')}:{c.get('line')} could not run: {type(e).__name__}: {str(e)[:200]}")
        if ctx.log is None:
            traceback.print_exc()
        return None, f"{type(e).__name__}: {str(e)[:150]}"
    finally:
        if db is not None and sandbox is not None:
            sandbox.drop(db)
    for v, rs in m["results"].items():
        for r in rs:
            if r.ops == 0 and r.errors.get("first_error"):
                return None, f"{v}: {r.errors['first_error']}"
    if scn.code == "poll_then_mark" and all(not r.counters.get("acts") for r in m["results"]["before"]):
        return None, "the poll found none of the generated rows"
    if scn.code == "fk_without_index" and all(r.p50_wait_ms is None for r in m["results"]["before"]):
        first = next((r.errors.get("first_error") for r in m["results"]["before"] if r.errors.get("first_error")), "")
        return None, f"no parent delete ran{': ' + first if first else ''}"
    return m, ""


def title(c: dict, scn=None) -> str:
    t = (c.get("tables") or [""])[0] or "a table"
    fk = c.get("fk") or {}
    call = (c.get("call") or {}).get("what") or "a call"
    how = ("without WAL or a busy timeout" if not c.get("wal") and not c.get("busy_timeout_ms") else
           "without WAL" if not c.get("wal") else "without a busy timeout")
    return TITLES.get(c["scenario"], TITLES["unknown"]).format(t=t, parent=fk.get("parent") or t, child=fk.get("child") or "its child",
                                                                 what=call, col=c.get("column") or "a value", how=how)


def _site(c: dict) -> dict:
    return {"file": c.get("file"), "line": c.get("line"), "symbol": c.get("symbol") or ""}


def _plain(kind, c: dict, state: str, reason: str, *, source: str, evidence: dict | None = None) -> dict:
    return finding(kind.name, id=c["id"], title=title(c), site=_site(c), outcome=outcome(kind.name, state, reason, source=source, evidence=evidence or {}),
                   proof=proof(source="claimed", measures=[]), harm=scenarios.HARM.get(c["scenario"], "speed"), severity="low", confidence="low",
                   summary=(c.get("why") or "")[:300],
                   extra={"scenario": c["scenario"], "engine": c.get("engine") or "", "tables": [t for t in c.get("tables") or [] if t][:6],
                          "shape": shape_of(c)})


def shape_of(c: dict) -> dict:
    steps = []
    for s in (c.get("steps") or [])[:24]:
        st = {"line": s.get("line"), "op": s.get("op") or "other"}
        if s.get("table"):
            st["table"] = str(s["table"])[:60]
        if s.get("lock"):
            st["lock"] = s["lock"]
        if s.get("what"):
            st["what"] = s["what"]
        steps.append(st)
    return {"form": c.get("form") or ("begin_commit" if c["scenario"] in ("call_in_transaction", "lock_order", "sqlite_deferred_begin") else "none"),
            "begin_line": c.get("line") if c["scenario"] in ("call_in_transaction", "lock_order", "sqlite_deferred_begin") else None,
            "end_line": c.get("end_line"), "steps": steps}


def workers_of(scn, m: dict) -> dict:
    pts = m.get("workers") or []
    return {"measure": scn.verdict, "points": [{"n": p["n"], "before": p.get("before"), "after": p.get("after")} for p in pts],
            "production": "unknown"} if pts else {}


def assumptions(c: dict, scn, m: dict, facts: dict) -> list[str]:
    out = []
    pts = m.get("workers") or []
    one = next((p for p in pts if p["n"] == 1), None)
    if one is not None and not one.get("before") and any(p.get("before") for p in pts if p["n"] > 1) and scn.verdict != "throughput":
        out.append("Fires only with more than one worker; how many run in production is not known.")
    elif pts:
        out.append(f"Measured with {', '.join(str(p['n']) for p in pts)} sessions; how many run in production is not known.")
    if scn.code == "poll_then_mark":
        out.append(f"The act (a post, a send) happens between the poll and the mark; a {scn.think_ms:g} ms pause stands in for it.")
        if c.get("mark_symbol") and c.get("mark_symbol") != c.get("symbol"):
            out.append(f"The poll ({c.get('symbol')}) and the mark ({c.get('mark_symbol')}) are separate calls; whoever calls them decides the order.")
    if scn.code == "call_in_transaction":
        out.append(f"{scn.hot_rows} rows are touched by concurrent requests; a {scn.think_ms:g} ms pause stands in for the call.")
    if scn.code == "read_modify_write":
        out.append(f"{scn.hot_rows} rows are updated by concurrent requests; the value written is computed from the value read (the rules read it so, not checked).")
    if scn.statements == "modelled":
        out.append("Statements modelled on the table names" + (f": {facts.get('fallback')}" if facts.get("fallback") else "") + ".")
    if scn.engine == "postgres":
        out.append("Sandbox durability off (fsync, synchronous_commit): absolute rates are higher than on a real server.")
    return [a[:160] for a in out][:6]


def _origin(f: dict, c: dict, queries: dict) -> None:
    if (f.get("origin") or {}).get("kind") not in (None, "unknown"):
        return
    q = queries.get(c.get("origin_site"))
    if q:
        f["origin"] = origin_of(q)


def _production(out_dir) -> dict | None:
    try:
        return json.loads((Path(out_dir) / "db_locks.json").read_text())
    except (OSError, ValueError):
        return None


def _production_facts(f: dict, c: dict, production: dict | None) -> None:
    """The sampled watch's counts beside the finding (production evidence; never a verdict input here)."""
    if not production:
        return
    for conn in (production.get("connections") or {}).values():
        if conn.get("engine") != "postgres" or not conn.get("samples"):
            continue
        out = {"source": "watch", "samples": int(conn.get("samples") or 0), "lock_wait_samples": int(conn.get("lock_wait_samples") or 0),
               "idle_in_tx_samples": int(conn.get("idle_in_tx_samples") or 0),
               "deadlocks": int((conn.get("counters_delta") or {}).get("deadlocks") or 0)}
        tables = {t.split(".")[-1] for t in c.get("tables") or []}
        out["waits_on_these_tables"] = sum(int(p.get("samples") or 0) for p in conn.get("blocking_pairs") or []
                                           if str(p.get("relation") or "").split(".")[-1] in tables)
        if c["scenario"] == "fk_without_index":
            fk = c.get("fk") or {}
            hit = next((x for x in conn.get("fk_without_index") or [] if str(x.get("child", "")).split(".")[-1] == fk.get("child")), None)
            if hit:
                out["parent_deletes"] = hit.get("parent_deletes")
        f["production"] = out
        return
