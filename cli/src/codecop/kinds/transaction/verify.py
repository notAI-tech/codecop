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
from .measure import OverTime, judge, measure, median, outcome_of, proof_of
from .schedule import SqliteDb

INTERNAL = "internal error: "        # a session stopped on CodeCop's own error, not on the database's answer (schedule.run_once)

ORDER = {"poll_then_mark": 0, "read_modify_write": 1, "lock_order": 2, "sqlite_deferred_begin": 3, "sqlite_no_wal_timeout": 4,
         "queue_claim": 5, "call_in_transaction": 6, "fk_without_index": 7, "row_lock_order": 8, "check_then_insert": 1,
         "next_number": 1, "next_number_cliff": 1,
         "act_without_claim": 0, "check_then_debit": 0}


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
    # within a scenario, the call sites that run most first (a request path, then a job; in a loop before not): the
    # kind's time bound leaves the coldest not run
    # a candidate a hunt lead named (hunt.py) runs first, in slots and time of its own on top of the rules' (_lead_cap)
    order_key = lambda c: (0 if c.get("hunt") else 1, ORDER.get(c["scenario"], 9), -_value(c, queries), c.get("file") or "",  # noqa: E731
                           c.get("line") or 0)
    queue = [(c, False) for c in sorted([c for c in cands if not modelled[id(c)]], key=order_key)] + \
            [(c, True) for c in sorted([c for c in cands if modelled[id(c)]], key=order_key)]
    max_s = float(cfg.get("max_seconds") or 0)
    cfg = {**cfg, "until": time.monotonic() + max_s if max_s > 0 else None, "_same_schedule": {}}
    cfg_m = None            # the modelled phase's bound, set when it begins
    # schedules started, rule candidates and hunt leads apart: a lead has slots of its own on top of max_scenarios
    # ([hunt] max_lead_scenarios) and the time it takes is added to the bound, so a lead never costs a rule its turn
    out, ran, cap = [], {False: 0, True: 0}, {False: int(cfg["max_scenarios"]), True: _lead_cap(ctx)}
    sandbox = None
    sandbox_why: dict = {"sandbox": "did not start"}
    mongo = None            # a MongoDB sandbox, for the scenarios that run there (claim.py)
    used: dict[str, list] = {}      # scenario: [schedules started, seconds], named by a schedule the cap or the bound left out
    cfg["_used"] = used
    try:
        i = 0
        while i < len(queue):
            c, late = queue[i]
            i += 1
            if late and cfg_m is None:
                until = time.monotonic() + float(cfg.get("modelled_seconds") or 0)
                cfg_m = {**cfg, "until": min(until, cfg["until"]) if cfg.get("until") is not None else until, "cut_at_until": True}
            f = None
            answer = ctx.answer(kind._key(ctx, c)) if c.get("ask") else None
            if c.get("flag"):          # a fact the rules read exactly, with no scenario that measures it
                f = _plain(kind, c, "not_judged", "transaction.claimed", source="claimed", evidence=dict(c["flag"]))
            elif c.get("ask") and answer is None:
                f = _plain(kind, c, "not_judged", "not_asked", source="claimed")
            elif answer is not None and (answer.get("scenario") == "none" or answer.get("concurrent") is False):
                f = _plain(kind, c, "nothing_to_gain", "transaction.already_safe", source="claimed",
                           evidence={"agent": (answer.get("why") or "")[:200]})
            else:
                if answer and answer.get("scenario") in scenarios.CODES:
                    c["scenario"] = answer["scenario"]
                eng = engine_for(c)
                again = "_replay_why" in c        # its first pass counted already
                if eng == "mongodb" and c["scenario"] == "act_without_claim" and cfg["sandbox"] and not again and ran[bool(c.get("hunt"))] >= cap[bool(c.get("hunt"))]:
                    f = _plain(kind, c, "not_judged", "transaction.not_run", source="claimed",
                               evidence={"max_scenarios": cap[bool(c.get("hunt"))], "used_by": _used_by(used)})
                elif eng == "mongodb" and c["scenario"] == "act_without_claim" and cfg["sandbox"]:
                    from .claim import mongo_sandbox
                    if mongo is None:
                        try:
                            mongo = mongo_sandbox(cfg, ctx.say)
                        except Exception as e:      # noqa: BLE001 -- no container runtime or image: not judged, says why
                            ctx.say(f"transaction: the MongoDB sandbox did not start ({str(e)[:160]})")
                            mongo = False
                    if mongo is False:
                        f = _plain(kind, c, "not_judged", "sandbox_could_not_run", source="claimed", evidence={"sandbox": "did not start"})
                    else:
                        c["engine"] = eng
                        ran[bool(c.get("hunt"))] += 0 if again else 1
                        t0 = time.monotonic()
                        f = _bounded(kind, ctx, c, cfg_m if late else cfg, inventory, catalog, mongo, answer, fallback="only" if again else late)
                        _lead_time(c, t0, cfg, cfg_m)
                        if f is None:
                            queue.insert(max(i, next((n for n, (_, lt) in enumerate(queue) if lt), len(queue))), (c, True))
                            continue
                elif eng not in ("postgres", "sqlite"):
                    f = _plain(kind, c, "not_judged", "transaction.engine_not_supported", source="claimed", evidence={"engine": eng})
                elif not cfg["sandbox"]:
                    f = _plain(kind, c, "not_judged", "sandbox_could_not_run", source="claimed", evidence={"sandbox": "off"})
                elif not again and ran[bool(c.get("hunt"))] >= cap[bool(c.get("hunt"))]:
                    f = _plain(kind, c, "not_judged", "transaction.not_run", source="claimed",
                               evidence={"max_scenarios": cap[bool(c.get("hunt"))], "used_by": _used_by(used)})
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
                        ran[bool(c.get("hunt"))] += 1
                    t0 = time.monotonic()
                    f = _bounded(kind, ctx, c, cfg_m if late else cfg, inventory, catalog, sandbox, answer,
                                 fallback="only" if again else late)
                    _lead_time(c, t0, cfg, cfg_m)
                    if f is None:
                        # its modelled form, in the modelled phase in its scenario's place (correctness first there too)
                        j = max(i, next((n for n, (_, lt) in enumerate(queue) if lt), len(queue)))
                        while j < len(queue) and order_key(queue[j][0]) <= order_key(c):
                            j += 1
                        queue.insert(j, (c, True))
                        continue
            if f is None:
                continue
            _origin(f, c, queries)
            _production_facts(f, c, production)
            out.append(f)
    finally:
        if sandbox:
            sandbox.stop()
        if mongo:
            from .claim import close_sessions
            close_sessions(mongo)
            mongo.stop()
    return out


def _lead_cap(ctx) -> int:
    """[hunt] max_lead_scenarios: the schedules hunt leads may start on top of max_scenarios."""
    try:
        from ... import cli, hunt
        return int(hunt.settings_of(cli.load_config(Path(ctx.root)))["max_lead_scenarios"])
    except Exception:       # noqa: BLE001 -- a bad setting: the default
        from ... import hunt
        return int(hunt.SETTINGS["max_lead_scenarios"])


def _lead_time(c: dict, t0: float, *cfgs) -> None:
    """A hunt lead's schedule time is added to the time bound: the rule candidates keep all of max_seconds."""
    if c.get("hunt"):
        for x in cfgs:
            if x is not None and x.get("until") is not None:
                x["until"] += time.monotonic() - t0


def _value(c: dict, queries: dict) -> int:
    """How often the candidate's call site runs, by what reaches it: 2 a request path, 1 a job, +1 inside a loop."""
    q = queries.get(c.get("origin_site")) or {}
    kinds = {o.get("kind") for o in q.get("origins") or [] if isinstance(o, dict)}
    return (2 if "http" in kinds else 1 if "job" in kinds else 0) + (1 if q.get("in_loop") else 0)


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
    t0 = time.monotonic()
    try:
        return run_one(kind, ctx, c, cfg, inventory, catalog, sandbox, answer, fallback=fallback)
    except OverTime:
        return _over_time(kind, c, cfg)
    finally:
        u = cfg.get("_used", {}).setdefault(c["scenario"], [0, 0.0])
        u[0] += 1
        u[1] += time.monotonic() - t0


def _over_time(kind, c: dict, cfg: dict) -> dict:
    return _plain(kind, c, "not_judged", "transaction.not_run", source="claimed",
                  evidence={"max_seconds": float(cfg.get("max_seconds") or 0), "time_bound": "reached", "used_by": _used_by(cfg.get("_used") or {})})


def _used_by(used: dict) -> dict:
    """{scenario: "N schedules, S s"}: what ran before a schedule the cap or the time bound left out."""
    return {k: f"{n} schedule{'s' if n != 1 else ''}, {s:.0f} s" for k, (n, s) in sorted(used.items(), key=lambda kv: -kv[1][1])}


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
    # another call site of this run with the same schedule (the same statements bound the same way, the same settings):
    # its measurement stands for this one too, instead of running the schedule again
    same = cfg.get("_same_schedule")
    same_key = _modelled_key(c, facts, cfg, sandbox) if isinstance(same, dict) else ""
    if same_key and same_key in same:
        return _same_as(c, same[same_key])
    if fallback == "only" and facts.get("statements") == "extracted":
        m, why = None, c.get("_replay_why") or ""      # measured in the first pass: it did not replay
    else:
        m, why = _measure(ctx, c, scn, cfg, sandbox)
    if m is None and why.startswith(INTERNAL):
        # CodeCop's own error stopped the sessions: no verdict, and no fallback that could read "nothing collided"
        return _plain(kind, c, "not_judged", "internal_error", source="claimed", evidence={"why": why[:160], "statements": facts.get("statements")})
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
    elif code == "check_then_insert" and v["state"] in ("fixed", "blocked") and median(m["runs"].get("after_lock") or [], "duplicates"):
        # one request per key at a time still wrote duplicates: the read does not find the row the insert writes (a column
        # left to a default the definition lacks), so the count is not the race
        v = {**v, "state": "not_judged", "reason": "transaction.not_replayable",
             "evidence": {**(v.get("evidence") or {}), "measured_state": v["state"],
                          "why": "the read did not find the row the insert wrote: duplicates with a lock on the key too"}}
    elif code == "next_number" and v["state"] in ("fixed", "blocked") and any(p["n"] == 1 and p.get("before") for p in m.get("workers") or []):
        # one create at a time still failed: the read does not find the numbers the writes set, so the count is not the race
        v = {**v, "state": "not_judged", "reason": "transaction.not_replayable",
             "evidence": {**(v.get("evidence") or {}), "measured_state": v["state"],
                          "why": "creates failed with one session too: the read did not find the numbers written"}}
    fk = c.get("fk") or {}
    if code == "fk_without_index" and v["state"] == "fixed" and fk.get("parent_deletes") == 0:
        v = {**v, "state": "nothing_to_gain", "reason": "transaction.rarely_runs",
             "evidence": {**(v.get("evidence") or {}), "parent_deletes": 0, "source": "catalog"}}
    elif code == "fk_without_index" and v["state"] == "fixed" and fk.get("source") != "catalog":
        # the gain grows with the child table and matters as often as parents are deleted: neither is known without a
        # catalog, so the measured ratio is shown and the verdict waits on a production fact
        v = {**v, "state": "not_judged", "reason": "needs_production_fact",
             "evidence": {**(v.get("evidence") or {}), "child_rows_modelled": facts.get("children"), "needs": "child rows and parent deletes"}}
    rt = {"engine": "postgresql" if scn.engine == "postgres" else scn.engine,
          "version": sandbox.version if scn.engine in ("postgres", "mongodb") else __import__("sqlite3").sqlite_version,
          "settings": sandbox.server_settings if scn.engine == "postgres" else {} if scn.engine == "mongodb" else
          {f"before {k}": val for k, val in (scn.db_settings.get("before") or {"journal_mode": "wal", "busy_timeout_ms": 5000}).items()}
          | ({f"after {k}": val for k, val in scn.db_settings["after"].items()} if scn.db_settings.get("after") != scn.db_settings.get("before") else {})}
    p = proof_of(scn, m, v, rt, inputs={"family": f"generated rows, {scn.statements} statements", "typical": scn.compared[:60],
                                        "observed": "not measured in production"})
    o = outcome_of(v)
    if answer and answer.get("why"):
        o["evidence"]["agent"] = answer["why"][:200]
    fix = dict(scn.fix)
    for name, text in sorted((facts.get("value_texts") or {}).items(), key=lambda kv: -len(kv[0])):    # the ORM's «value» as written
        fix = {k: x.replace(f":{name}", f"«{text}»") if isinstance(x, str) and k != "change" else x for k, x in fix.items()}
    if answer and answer.get("fix_after"):
        fix = {"change": fix.get("change", ""), "before": answer.get("fix_before") or fix.get("before", ""), "after": answer["fix_after"]}
    if code == "check_then_insert":
        # both fixes measured and shown; neither chosen for the code (a unique index is a schema decision)
        o["evidence"]["fixes"] = {name: {"duplicates_before": median(m["runs"]["before"], "duplicates"),
                                         "duplicates_after": median(m["runs"][var], "duplicates")}
                                  for name, var in (("unique_index", "after"), ("lock", "after_lock")) if m["runs"].get(var)}
        dup = median(m["runs"]["before"], "duplicates")
        if o["state"] in ("fixed", "blocked") and dup:
            c = {**c, "why": f"requests at the same time wrote duplicate rows in the sandbox (median {dup:g} per run): " + (c.get("why") or "")}
    elif code in ("next_number", "next_number_cliff"):
        # both fixes measured and shown; neither chosen (a sequence leaves gaps, a counter row makes creates wait)
        o["evidence"]["fixes"] = {name: {"failed_before": median(m["runs"]["before"], "failed_writes"),
                                         "failed_after": median(m["runs"][var], "failed_writes")}
                                  for name, var in (("sequence", "after"), ("counter_row", "after_lock")) if m["runs"].get(var)}
        bad = median(m["runs"]["before"], "failed_writes")
        if o["state"] in ("fixed", "blocked") and bad:
            what = "creates at once" if code == "next_number" else "creates one at a time after the seeded rows"
            c = {**c, "why": f"{bad:g} of {scn.of} {what} failed or shared a number in the sandbox (median of {len(m['runs']['before'])} runs): "
                             + (c.get("why") or "")}
    elif v["variant"] == "after_lock":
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
    if same_key:
        same[same_key] = out
    return out


def _same_as(c: dict, f: dict) -> dict:
    """The finding of another call site with the same schedule, as this call site's (its id, place and shape)."""
    out = json.loads(json.dumps(f, default=str))
    out.update(id=c["id"], title=title(c)[:200], site={k: v for k, v in _site(c).items() if v is not None},
               summary=(c.get("why") or "")[:300], shape=shape_of(c))
    ((out.get("outcome") or {}).setdefault("evidence", {}))["reused_measurement"] = {"same_schedule_as": f.get("id")}
    return out


# A schedule on modelled statements is shown, never judged: what it shows depends only on the schedule (its facts), the
# kind's settings and the server, not on the repository's data. An earlier scan of the same out dir that ran the same
# schedule is shown again instead of spending modelled_seconds on it once more (marked `reused_measurement`).
MODELLED_FILE = "transaction-modelled.json"
SCHEDULE_VERSION = "2"      # bumped when the harness measures a schedule differently: every kept result is run again
_SCHEDULE_SETTINGS = ("runs", "sessions", "poll_sessions", "operations", "think_ms", "call_ms", "work_ms", "hot_rows", "check_gap_ms", "items", "batch",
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
        elif scn.engine == "mongodb":
            from .claim import MongoDb

            def make_db(_settings):
                return MongoDb(sandbox)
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
            if r.errors.get("internal"):
                return None, f"{INTERNAL}{v}: {r.errors.get('internal_error') or ''}"
            if r.ops == 0 and r.errors.get("first_error"):
                return None, f"{v}: {r.errors['first_error']}"
    if scn.code in ("poll_then_mark", "act_without_claim") and all(not r.counters.get("acts") for r in m["results"]["before"]):
        return None, "the poll found none of the generated rows"
    if scn.code == "fk_without_index" and all(r.p50_wait_ms is None for r in m["results"]["before"]):
        first = next((r.errors.get("first_error") for r in m["results"]["before"] if r.errors.get("first_error")), "")
        return None, f"no parent delete ran{': ' + first if first else ''}"
    return m, ""


def title(c: dict, scn=None) -> str:
    t = (c.get("tables") or [""])[0] or "a table"
    fk = c.get("fk") or {}
    call = (c.get("call") or {}).get("what") or "a call"
    how = c.get("how") or ("without WAL or a busy timeout" if not c.get("wal") and not c.get("busy_timeout_ms") else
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
        out.append("Runs overlap only when one outlasts the time between runs, or a second worker or a manual run starts; "
                   "not claimed for production.")
        if c.get("mark_symbol") and c.get("mark_symbol") != c.get("symbol"):
            out.append(f"The poll ({c.get('symbol')}) and the mark ({c.get('mark_symbol')}) are separate calls; whoever calls them decides the order.")
    if scn.code == "act_without_claim":
        out.append(f"The act ({(c.get('act_text') or 'a send')[:50]}) is a {scn.think_ms:g} ms pause here; how long the real one takes "
                   "is not known.")
        out.append(f"A second request (a second click, a retry, an overlapping run) for the same row comes "
                   f"{facts.get('second_ms', 100):g} ms after the first; that it happens in production is not claimed.")
    if scn.code == "call_in_transaction":
        out.append(f"{scn.hot_rows} rows are touched by concurrent requests; a {scn.think_ms:g} ms pause stands in for the call.")
    if scn.code == "read_modify_write":
        out.append(f"{scn.hot_rows} rows are updated by concurrent requests; the value written is computed from the value read (the rules read it so, not checked).")
    if scn.code == "check_then_insert":
        out.append(f"{scn.sessions} requests at once, {scn.hot_rows} new keys a round; {scn.think_ms:g} ms from the read's answer to the insert.")
        if facts.get("dropped_optional"):
            out.append("A filter the code adds at run time was left out of the read and of the key.")
    if scn.code == "check_then_debit":
        out.append(f"{scn.sessions} requests at once, {scn.hot_rows} rows a round, each holding one debit; {scn.think_ms:g} ms from the "
                   "read to the write.")
        out.append("The application's check is modelled as value >= amount; the read is the row's value by its key.")
    if scn.code == "next_number":
        out.append(f"{scn.sessions} creates at once, {scn.operations} each; {scn.think_ms:g} ms from reading the last number to the write.")
    if scn.code == "next_number_cliff":
        cl = c.get("cliff") or {}
        out.append(f"No concurrency: the table seeded up to {10 ** int(cl.get('width') or 1) - 1:,}"
                   + (" numbers" if cl.get("kind") == "pad_width" else " as its highest number") + "; when it gets there is not known.")
    if scn.code in ("next_number", "next_number_cliff"):
        if facts.get("scope"):
            out.append(f"Numbered per {', '.join(facts['scope'])}: the creates measured share one; creates for different ones never collide.")
        if facts.get("form") == "code":
            out.append("The number is formatted as the code does (prefix modelled); the write sets it and the columns the table requires.")
        else:
            out.append("The repository's trigger runs as written; the insert sets only the columns the table requires.")
    if scn.statements == "modelled":
        out.append("Statements modelled on the table names" + (f": {facts.get('fallback')}" if facts.get("fallback") else "") + ".")
    if scn.engine == "postgres" and scn.code != "act_without_claim":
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
