"""The calls kind's package-E3 shapes: a client built per call whose proof is not the stand-in's connection count alone, and
calls made one after another in a loop.

- An LLM SDK client (OpenAI, Anthropic) is replayed as the httpx client each one builds inside (rules.REPLAY_CLIENT): the
  SDK's own set-up is not counted, so the saving is a lower bound. Nothing here; the client measurement is the calls kind's.
- A boto3 client or session per call: its build time (the service model loaded each time) in the exec container with the
  real boto3 at the repository's pin, made-up credentials and no request sent (kinds/standin_builds.py).
- A database pool or engine per call: one new connection per call, `SELECT 1` on a new connection each time against one
  reused, in the dbconn kind's PostgreSQL sandbox (trust auth on loopback: a lower bound).
- Calls in a loop (`calls_in_loop`): `loop_items` calls one after another against at most `loop_bound` in flight (a bounded
  gather, a thread pool for sync code), or one batched call for an embeddings API, on the stand-in at the simulated round
  trip; the same request bodies in the same order, the answers hashed in item order. Calls not shown independent are a
  flag with the reason (`calls.independence_not_shown_flag_only`), never measured into a win.
"""

from __future__ import annotations

from pathlib import Path

from .. import finding, measure as kmeasure, negligible_ms, outcome, proof, sameness
from . import measure as M, rules

DB_WORDS = "a new pool per call opens a new database connection per call"


def judge(kind, ctx, c, ms) -> dict | None:
    """The measurement of the E3 shapes ({m, verdict, how} or {error, ...}); None when the calls kind's own applies."""
    sc = c["scenario"]
    if c.get("on_purpose"):
        return {"error": "on_purpose"}
    if sc == "calls_in_loop":
        if not c.get("independent"):
            return {"error": "dependent"}
        m = ms.inloop(c)
        v = M.time_verdict(m, float(ms.st["min_gain"]))
        return {"m": m, "verdict": "no_gain" if v == "shared" else v, "how": "loop"}
    if sc != "client_per_call":
        return None
    if c.get("runtime") == "python" and c.get("call") in rules.DB_POOL_CALLS:
        m = ms.db(c, ctx.say)
        return {"m": m, "verdict": M.db_verdict(m, float(ms.st["min_gain"])), "how": "db"}
    if c.get("shape") == "boto3.build":
        return _boto3(ctx, c, ms)
    return None


def _boto3(ctx, c, ms) -> dict:
    from ... import exec as X
    from ..calls.measure import med, spread
    from ..standin_builds import snippet
    got = snippet(c["call"], {"service": c.get("service") or "s3"})
    if got is None:
        return {"error": "no_stand_in"}
    code, imports = got
    ex = X.Exec.of(Path(ctx.root), Path(ctx.out_dir))
    r = ex.run(op="setup_build", plan={"what": "standin", "calls": int(ms.st["calls"]), "runs": int(ms.st["runs"]), "seed": 1},
               snippet=code, imports=imports, proof_level="replay", purpose="exec-standin", ref=f"{c.get('file')}:{c.get('line')}",
               finding=c["id"])
    if not r["ok"]:
        return {"error": "exec", "r": r}
    data = r["result"].get("data") or {}
    sides = data.get("sides") or {}
    same = r["result"].get("same") or {}
    m = {"runtime": f"boto3 {(r.get('ran') or {}).get('libs', {}).get('boto3', '')} (exec container)".replace("  ", " "),
         "calls": data.get("calls"), "runs": data.get("runs"), "same": bool(same.get("held")), "service": c.get("service") or "s3"}
    m["before"] = {"ms": med((sides.get("per_call") or {}).get("ms") or []), "spread": spread((sides.get("per_call") or {}).get("ms") or [])}
    m["after"] = {"ms": med((sides.get("once") or {}).get("ms") or []), "spread": spread((sides.get("once") or {}).get("ms") or [])}
    return {"m": m, "verdict": M.time_verdict(m, float(ms.st["min_gain"])), "how": "build", "ran": r}


# --- findings ------------------------------------------------------------------------------------------------------------------

def special(kind, ctx, c, j, info, site, title) -> dict | None:
    """A finding for an E3 outcome that is not a measurement (on purpose, not independent), else None."""
    err = j.get("error")
    if err == "on_purpose":
        why = str(c.get("on_purpose") or "")
        info["on_purpose"] = why[:200]
        o = outcome(kind.name, "nothing_to_gain", "calls.per_call_on_purpose", source="claimed",
                    evidence={"stated": why[:160], "by": c.get("purpose_note") or "code"})
        return finding(kind.name, id=c["id"], title=f"{c['call']} built per call in {c.get('function') or 'a function'}, on purpose",
                       site=site, outcome=o, severity="low", confidence="medium",
                       summary=f"Built per call on purpose: \"{why[:200]}\". CodeCop does not call one shared client a fix here.",
                       extra={"calls": info})
    if err == "dependent":
        why = str(c.get("dependent_why") or "")
        info["dependent_why"] = why
        over = f" over `{c['items_from']}` (line {c.get('loop_line')})" if c.get("items_from") else ""
        o = outcome(kind.name, "not_judged", "calls.independence_not_shown_flag_only", source="claimed",
                    evidence={"why": why[:160], **({"loop_line": c.get("loop_line"), "items": c["items_from"]} if over else {})},
                    next_step="read_by_hand")
        return finding(kind.name, id=c["id"], title=title, site=site, outcome=o, severity="low", confidence="low",
                       summary=f"Calls one after another in a loop{over}{helper_words(c)}; not measured as a win: {why}."[:300], extra={"calls": info})
    if err == "exec":
        from ..execproof import failed
        return finding(kind.name, id=c["id"], title=title, site=site, outcome=failed(kind.name, j["r"]), severity="low", confidence="low",
                       extra={"calls": info})
    return None


def measured(kind, ctx, c, j, info) -> tuple[dict, dict | None, dict]:
    """(proof, fix, panel) of a measured E3 shape."""
    m, how = j["m"], j["how"]
    if how == "db":
        import statistics
        b, a = m["new_connection_ms"], m["pooled_ms"]
        mb, ma = round(statistics.median(b), 3), round(statistics.median(a), 3)
        pr = proof(source="sandbox", measures=[
            kmeasure("time_per_call", "ms", mb, ma, spread_before=(min(b), max(b)), spread_after=(min(a), max(a)), runs=len(b)),
            kmeasure("connections_opened", "count", m["calls"], 1, of=m["calls"])],
            same=sameness("same_output", True, compared=m["calls"], basis="SELECT 1 per call, the same answer"),
            runtime={"engine": "postgres", "version": m.get("version", ""), "settings": {
                "auth": "trust (no password, no TLS): a lower bound", "driver": "CodeCop's (pg8000): the pool's own set-up not counted",
                "network": m.get("network") or "loopback"}},
            scale={"name": "calls", "unit": "calls", "points": [m["calls"]], "at": m["calls"]},
            inputs={"family": "the dbconn kind's PostgreSQL sandbox", "typical": DB_WORDS}, level="replay")
        fix = {"change": "reuse_pool", "before": c.get("code") or c["call"],
               "after": f"# once per process (module level or the app's lifespan), with a bounded pool:\nengine = {c['call'].split('.')[-1]}(...)\n"
                        f"# in {c.get('function') or 'the function'}: use `engine`; dispose it at shutdown"}
        panel = {"conns": {"before": m["calls"], "after": 1, "calls": m["calls"]},
                 "per_call": {"before": mb, "after": ma, "saved_ms": round(mb - ma, 3)}, "runtime_label": "postgres sandbox"}
        return pr, fix, panel
    if how == "build":
        b, a = m["before"], m["after"]
        pr = proof(source="sandbox", measures=[
            kmeasure("time_per_call", "ms", b.get("ms"), a.get("ms"), spread_before=b.get("spread"), spread_after=a.get("spread"), runs=m.get("runs"))],
            same=sameness("same_output", bool(m.get("same")), compared=m.get("calls"), basis=f"{m.get('calls')} uses compared, built each call and once"),
            runtime={"engine": m.get("runtime"), "version": "", "settings": {"service": m.get("service"), "network": "none (no request sent)"}},
            scale={"name": "calls", "unit": "calls", "points": [m.get("calls")], "at": m.get("calls")},
            inputs={"family": "the client built with made-up credentials; nothing is sent", "typical": "service model loaded per build"},
            level="replay", ran=dict((j.get("ran") or {}).get("ran") or {}) or None)
        fix = {"change": "reuse_client", "before": c.get("code") or c["call"],
               "after": f"# once per process (boto3 clients are thread-safe; sessions are not):\n_client = boto3.client({m.get('service')!r}, ...)\n"
                        f"# in {c.get('function') or 'the function'}: use `_client`"}
        saved = round((b.get("ms") or 0) - (a.get("ms") or 0), 3)
        panel = {"per_call": {"before": b.get("ms"), "after": a.get("ms"), "saved_ms": saved}, "runtime_label": m.get("runtime")}
        return pr, fix, panel
    return _loop_proof(c, m)


def _loop_proof(c, m) -> tuple[dict, dict | None, dict]:
    b, a = m["before"], m["after"]
    n, bound = m["items"], m["bound"]
    batch = bool(m.get("batch"))
    ms = [kmeasure("loop_wall_ms", "ms", b.get("ms"), a.get("ms"), spread_before=b.get("spread"), spread_after=a.get("spread"), runs=m.get("runs")),
          kmeasure("requests_sent", "count", b.get("requests"), a.get("requests"), verdict=batch),
          kmeasure("peak_in_flight", "count", b.get("peak_in_flight"), a.get("peak_in_flight"), better="higher", verdict=False),
          kmeasure("connections_opened", "count", b.get("connections"), a.get("connections"), verdict=False)]
    fix_words = (f"one call with every input (up to {M.SETTINGS['batch_max']} a call)" if batch else
                 f"at most {bound} in flight ({'an errgroup with a limit' if c.get('runtime') == 'go' else 'a thread pool' if c.get('mode') == 'sync' else 'a bounded asyncio.gather' if c.get('runtime') == 'python' else 'a bounded pool'}), answers in item order")
    settings = {"round trip": f"{m['rtt_ms']:g} ms (simulated)", "in flight in the fix": str(1 if batch else bound),
                "TLS": "yes, stand-in certificate" if m.get("tls") else "no"}
    if m.get("item_ms"):
        settings["server time per input"] = f"{m['item_ms']:g} ms (kept in the batch)"
    pr = proof(source="sandbox", measures=ms,
               same=sameness("same_output", bool(m.get("same")), compared=n, basis=f"{n} answers hashed in item order, as written and {('batched' if batch else 'gathered')}"),
               runtime={"engine": m.get("runtime"), "version": "", "settings": settings},
               scale={"name": "items", "unit": "items", "points": [n], "at": n},
               schedule={"items": n, "bound": 1 if batch else bound, "rtt_ms": m["rtt_ms"]},
               inputs={"family": "the stand-in server; the same request bodies in the same order", "typical": fix_words}, level="replay")
    lib = c.get("lib") or ""
    after = bounded_fix_text(c.get("runtime") or "", c.get("mode") or "", bound, batch)
    fix = {"change": "batch_calls" if batch else "bounded_concurrency", "before": c.get("code") or c["call"], "after": after}
    panel = {"loop": {"items": n, "bound": 1 if batch else bound, "before_ms": b.get("ms"), "after_ms": a.get("ms"),
                      "requests": [b.get("requests"), a.get("requests")], "peak_in_flight": [b.get("peak_in_flight"), a.get("peak_in_flight")],
                      "saved_per_item_ms": round(((b.get("ms") or 0) - (a.get("ms") or 0)) / max(n, 1), 3), "batch": batch, "lib": lib,
                      "rtt_ms": m["rtt_ms"]},
             "runtime_label": m.get("runtime")}
    return pr, fix, panel


# The bounded form in the call site's own language; any other runtime gets the words, not another language's code.
BOUNDED = {
    "python": ("sem = asyncio.Semaphore({bound})   # the upstream's rate limit decides the bound\n"
               "async def one(x):\n    async with sem:\n        return await ...   # the same call\n"
               "results = await asyncio.gather(*(one(x) for x in items))   # answers in item order"),
    "python_sync": ("with concurrent.futures.ThreadPoolExecutor(max_workers={bound}) as ex:   # a session per thread for requests\n"
                    "    results = list(ex.map(fetch_one, items))   # answers in item order"),
    "node": ("// at most {bound} in flight; the upstream's rate limit decides the bound\n"
             "const results = new Array(items.length);\nlet next = 0;\n"
             "await Promise.all(Array.from({{ length: {bound} }}, async () => {{\n"
             "  while (next < items.length) {{ const i = next++; results[i] = await one(items[i]); }}   // the same call\n"
             "}}));   // answers in item order"),
    "go": ("g, ctx := errgroup.WithContext(ctx)\ng.SetLimit({bound})   // the upstream's rate limit decides the bound\n"
           "results := make([]Result, len(items))\nfor i, x := range items {{\n"
           "\ti, x := i, x\n\tg.Go(func() error {{ r, err := one(ctx, x); results[i] = r; return err }})   // the same call\n}}\n"
           "if err := g.Wait(); err != nil {{ return err }}   // answers in item order"),
    "rust": ("let results: Vec<_> = futures::stream::iter(items)\n    .map(|x| async move {{ one(x).await }})   // the same call\n"
             "    .buffered({bound})   // at most {bound} in flight, answers in item order\n    .collect().await;"),
    "java": ("ExecutorService pool = Executors.newFixedThreadPool({bound});   // the upstream's rate limit decides the bound\n"
             "List<Future<Result>> futures = pool.invokeAll(items.stream().map(x -> (Callable<Result>) () -> one(x)).toList());\n"
             "// read the futures in order: answers in item order"),
}


def bounded_fix_text(runtime: str, mode: str, bound: int, batch: bool) -> str:
    """The fix of calls in a loop, written in the call site's language (in words for a runtime with no template)."""
    if batch:
        if runtime == "python":
            return ("vecs = []\nfor i in range(0, len(texts), 2048):   # the API takes a list\n"
                    "    r = await client.embeddings.create(input=texts[i:i + 2048], model=...)\n    vecs += [d.embedding for d in r.data]")
        return "Send the inputs in one call (the API takes a list; keep its per-call limit), and map the answers back in item order."
    key = "python_sync" if runtime == "python" and mode == "sync" else runtime
    if key in BOUNDED:
        return BOUNDED[key].format(bound=bound)
    return (f"Run the independent calls with at most {bound} in flight (a bounded pool or semaphore), keep the answers in item "
            "order, and choose the bound from the upstream's rate limit, not the item count.")


def loop_outcome(kind, ctx, c, m, verdict, info, pr) -> dict:
    """The outcome of a measured loop: fixed when the time drops by `min_gain` beyond the spread with the same answers, judged at
    the item count of a note, the code, or a stated default ("sized by assumption", with from how many items it matters)."""
    if verdict == "differs":
        return outcome(kind.name, "blocked", "fix_results_differ")
    if verdict != "gain":     # no saving beyond the spread: no problem was measured
        return outcome(kind.name, "nothing_to_gain", "already_cheap_measured", evidence={"no_gain_beyond_spread": True})
    # A trade-off is never a win: time bought with many more calls in flight or connections opened than as written.
    rise = float(M.settings_of(ctx.settings)["loop_max_rise"])
    b, a = m.get("before") or {}, m.get("after") or {}
    costs = {k: [b.get(k), a.get(k)] for k in ("peak_in_flight", "connections")
             if isinstance(b.get(k), (int, float)) and isinstance(a.get(k), (int, float)) and a[k] > rise * max(b[k], 1)}
    if costs:
        return outcome(kind.name, "blocked", "calls.fix_raises_concurrency",
                       evidence={"trade_off": True, "verified": True, "costs": costs, "max_rise": rise, "bound": m.get("bound"),
                                 "loop_ms": [b.get("ms"), a.get("ms")]},
                       next_step="measure a lower bound (calls.loop_bound) or batch the calls")
    from ... import expected
    from ...mattersfrom import for_loop
    try:
        from ...heat import config_of
        cfg = config_of(ctx.root)
    except Exception:       # noqa: BLE001
        cfg = {}
    res = expected.Resolver(ctx.root, ctx.out_dir, cfg)
    about = [f"symbol:{c.get('file')}#{c.get('function')}" if c.get("function") else None, f"file:{c.get('file')}"]
    code = [{"key": "items", "value": int(c["items_code"]), "ref": f"{c.get('file')}:{c.get('loop_line') or c.get('line')}"}] \
        if isinstance(c.get("items_code"), int) and c["items_code"] > 0 else []
    size = res.resolve("items", about, code)
    res.depends(size, c["id"])
    res.save(kind.name)
    lp = info.get("loop") or {}
    per = float(lp.get("saved_per_item_ms") or 0)
    items = int(size.get("typical") or 0)
    pr["sized_by"] = {"key": "items", "typical": size.get("typical"), "max": size.get("max"), "judged_at": items, "source": size.get("source"),
                      "ref": size.get("ref") or "", "question": size.get("question") or "", "about": size.get("about") or ""}
    known = size.get("source") in ("note", "code")
    mf = for_loop({"saved_per_item_ms": per, "items": items if known else None, "saved_ms": per * items, "items_measured": lp.get("items"),
                   "items_basis": "a note" if size.get("source") == "note" else f"the code at {size.get('ref')}"},
                  {"negligible_saved_ms": negligible_ms(ctx.root)}, known)
    lp["judged_at"], lp["sized_by"], lp["matters_from"] = items, size.get("source"), (mf or {}).get("words")
    if known and per * items < negligible_ms(ctx.root):
        return outcome(kind.name, "nothing_to_gain", "negligible_gain", evidence={"verified": True, "matters_from": mf or {},
                                                                                  "worth": {"saved_ms": round(per * items, 3)}})
    ev = {"gate": "every run waits for the calls in turn", "saved_ms_at_size": round(per * items, 1), "items": items, "sized_by": size.get("source")}
    if mf:
        ev["matters_from"] = mf
    return outcome(kind.name, "fixed", "verified", evidence=ev,
                   next_step="" if known else "answer the item-count question (codecop learn expect --items)")


HIGH_MS, MEDIUM_MS = 100, 20        # time one run loses: the loop kind's lines


def severity(c, info, state) -> str:
    """From the time one run loses (what was measured, times the items of a loop), never from the scenario alone: a saved
    handshake per call is not high. A call without a timeout loses no measured time: a risk, low when the runtime gives up by
    itself. A size or duration nobody stated (an assumed item count, a stated call time) is never high."""
    if state != "fixed":
        return "low"
    lp = info.get("loop") or {}
    sc = c["scenario"]
    if sc == "calls_in_loop":
        if lp.get("sized_by") not in ("note", "code"):
            return "medium"
        return "high" if (lp.get("saved_per_item_ms") or 0) * (lp.get("judged_at") or 0) >= HIGH_MS else "medium"
    if sc == "no_timeout":
        return "low"            # a guard with no measured loss
    if sc == "blocking_in_async":
        st = info.get("stall") or {}
        lost = (st.get("before") or 0) - (st.get("after") or 0)
        literal = bool(c.get("sleep_s") or c.get("iterations"))        # else the call's time is a stated stand-in
        return "high" if lost >= HIGH_MS and literal else "medium" if lost >= MEDIUM_MS else "low"
    lost = (info.get("per_call") or {}).get("saved_ms") or 0
    return "high" if lost >= HIGH_MS else "medium" if lost >= MEDIUM_MS else "low"


def helper_words(c) -> str:
    h = c.get("helper") or {}
    return f" (through helper {h.get('name')}, {h.get('file')}:{h.get('at')})" if h else ""


def helper_summary(c) -> str:
    """What a site found through a helper says when nothing was measured (no stand-in for its library or protocol)."""
    if not c.get("helper"):
        return ""
    if c["scenario"] == "client_per_call":
        return (f"Each item of the loop opens and closes its own {c['call']} connection{helper_words(c)}; one connection for the "
                "whole loop would serve every item. Not measured: no stand-in for this protocol yet.")
    return f"Once per item of the loop{helper_words(c)}: {c['call']}. Not measured: no stand-in for this library yet."


def title(c) -> str:
    fn = c.get("function") or c.get("symbol") or "a function"
    if c.get("helper"):
        how = "one item at a time" if c.get("mode") == "sync" else "awaited one after another"
        return f"{c['call']} {how} in a loop ({fn}), through helper {c['helper'].get('name')}"
    if c.get("batch"):
        return f"{c['call']} once per text in a loop ({fn}): the API takes a list"
    if c.get("mode") == "sync":
        return f"{c['call']} one item at a time in a loop ({fn})"
    return f"{c['call']} awaited one after another in a loop ({fn})"


def summary(c, info) -> str:
    lp = info.get("loop") or {}
    if lp:
        how = "one batched call" if lp.get("batch") else f"at most {lp.get('bound')} in flight"
        return (f"{lp.get('items')} calls at {lp.get('rtt_ms', 0):g} ms round trip: {lp.get('before_ms', 0):.0f} ms one after another, "
                f"{lp.get('after_ms', 0):.0f} ms with {how}; same answers in the same order{helper_words(c)}. "
                + (f"{lp.get('matters_from')}" if lp.get("sized_by") not in ("note", "code") and lp.get("matters_from") else ""))[:300]
    return ""


def handoff_lines(cl: dict) -> list[str]:
    if cl.get("scenario") != "calls_in_loop":
        return []
    lp = cl.get("loop") or {}
    if lp.get("batch"):
        return ["Fix: send the inputs in one call (the API takes a list; keep its per-call limit), and map the answers back in order."]
    return ["Fix: run the independent calls with a bound (a semaphore or a bounded pool in the call site's language); keep the "
            "answers in item order. Choose the bound from the upstream's rate limit, not the item count."]
