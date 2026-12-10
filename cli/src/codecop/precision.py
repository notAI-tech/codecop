"""What a measured gain must also be before it is called a fix (the hand audit of proven fixes on public repositories).

Each rule reads only what a finished finding carries, so it runs at the source (the kind calls it on its own finding) and
on a saved findings.json or an uploaded bundle (winrules.kind_outcome calls `kind_outcome` here first).

  calls   a call without a timeout is a guard, never a proven fix: nothing was lost in the measurement, the harness only
          watched it wait. A flag (`calls.no_timeout_flag_only`, risk), low.
  regex   a shape rule's saving (a word loop, a keyword test, a pattern table) is measured at its own test sizes: not
          judged until the text's length is known (`needs_production_fact`); winrules holds the default-length rule
  loop    a stall measured at a payload size nobody stated (the default) is not judged: the size is the question
  possible  `is_possible` / `possible_words`: a fix measured with the same results at a size nobody stated is shown as a
          "Possible fix" (state not_judged, never counted as proven) with its measured threshold and the size question
  good practice  `good_practice_outcome` / `is_good_practice`: a blocking call in async code (written there or reached
          through a helper) replayed at a stated duration keeps the loop free with the same results: the right way to
          write it at any duration, shown as "Good practice" (not_judged / good_practice), never proven, never possible
  setup   a saving per call under the floor is a low value fix
  dbshape rows only counted: not a win when the measured time did not move (`dbshape_time_moved`)
  query   (`apply_queries`, after worth.py) a rewrite that drops a join while the statement has run-time parts taken as
          empty is not shown the same (`sameness_not_shown`: the parts may name the dropped table; at most a conditional
          fix); a DELETE outside any loop that saves under `rare_path_saved_ms` is a rare path; a win that rests on
          generated data giving one key some number of rows says that number (`evidence.rows_per_key`, in the worth
          words) with from how many rows per key it matters; above `[blockers] plausible_rows_per_key` (0: no limit) it is
          not proven (`sandbox_unlike_production`)
  rls     an index a policy finding proposes that a proven statement finding proposes too is that finding's fix
"""

from __future__ import annotations

import re

NEGLIGIBLE_MS = 1.0
TIME_MOVED = 0.9            # a rewrite whose time stays above this share of the time as written did not move it
SIZED_CHECKS = {"word_loop", "fold_keywords", "table", "bounded_count"}     # shape rules: the gain grows with the text
PLAUSIBLE_ROWS_PER_KEY = 0          # [blockers] plausible_rows_per_key: 0 = no limit, the assumption is only said
SOURCE = re.compile(r"\b(?:from|join)\s+([A-Za-z_][\w.\"`]*)", re.I)
CTE = re.compile(r"\b([A-Za-z_]\w*)\s+as\s*\(", re.I)
PART = re.compile(r"«([^»]*)»")


def dropped_tables(base: str, var: str) -> list[str]:
    """Tables the statement reads (not its own CTEs) that the rewrite no longer names anywhere."""
    own = {n.lower() for n in CTE.findall(base)}
    names = {n.replace('"', "").replace("`", "") for n in SOURCE.findall(base)}
    return sorted(n for n in names if n.lower() not in own and not re.search(rf"\b{re.escape(n.rsplit('.', 1)[-1])}\b", var, re.I))
DEMOTED = {"good_practice", "calls.no_timeout_flag_only", "calls.own_limit_flag_only", "needs_production_fact", "negligible_gain", "already_cheap_measured", "dbshape.at_most_one_row"}


def _num(x):
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def timeout_guard(o: dict, calls: dict) -> dict:
    """The outcome of a call measured to wait without a timeout: a risk flag with what bounds it, never Fixed."""
    ev = dict(o.get("evidence") or {})
    ev.update(verified=True, guard=True)
    if calls.get("own_limit_s"):
        ev["own_limit_s"] = calls["own_limit_s"]
    if calls.get("stream"):
        ev["stream"] = True
    return {"state": "not_judged", "reason": "calls.own_limit_flag_only" if calls.get("own_limit_s") else "calls.no_timeout_flag_only", "from": o.get("from") or "sandbox", "evidence": ev,
            "next_step": "set a timeout that fits this call"}


def _size(n) -> str:
    n = float(n or 0)
    for unit, size in (("MB", 1e6), ("KB", 1e3)):
        if n >= size:
            return f"{n / size:.3g} {unit}"
    return f"{int(n)} bytes"


def loop_possible(call_ms, at_size, mf: dict | None) -> dict:
    """The one line of an event-loop stall measured at a payload size nobody stated."""
    mf = mf or {}
    frm = f" from about {_size(mf['size'])}" if mf.get("size") else ""
    return {"words": f"stalls the loop about {float(call_ms or 0):.0f} ms at {_size(at_size)}{frm}; the real size is not known"}


def is_possible(o: dict | None) -> bool:
    """A "Possible fix": measured, same results, at a size nobody stated. Not judged, never counted as proven."""
    o = o if isinstance(o, dict) else {}
    ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
    if o.get("state") != "not_judged" or ev.get("size") == "unknown":
        return False
    return (o.get("reason") == "needs_production_fact" and bool(ev.get("verified") or ev.get("assumed") or ev.get("possible"))) or \
        (o.get("reason") == "sandbox_unlike_production" and bool(ev.get("rows_per_key"))) or \
        (o.get("reason") == LOOP_ASSUMED and ev.get("verified") is True and (_num((ev.get("worth") or {}).get("saved_per_item_ms")) or 0) > 0)


# a loop batch verified with the same rows per item (loopbench) whose item count nobody stated (loopworth.ASSUMED)
LOOP_ASSUMED = "loop_sized_by_assumption"


def is_good_practice(o: dict | None) -> bool:
    """"Good practice": replayed with the same results, the fix right at any size, the size or duration assumed."""
    return isinstance(o, dict) and o.get("state") == "not_judged" and o.get("reason") == "good_practice"


def good_practice_words(f: dict) -> str:
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    if not is_good_practice(o):
        return ""
    gp = (o.get("evidence") or {}).get("good_practice")
    return str(gp["words"]) if isinstance(gp, dict) and gp.get("words") else "the right way to write it at any size; measured only at an assumed one"


def _stated_duration(f: dict, cl: dict) -> bool:
    if cl.get("duration"):
        return cl["duration"] == "stated"
    typical = str(((f.get("proof") or {}).get("inputs") or {}).get("typical") or "") if isinstance(f.get("proof"), dict) else ""
    return typical.endswith("(stated)")      # older findings: the proof says where the duration came from


def good_practice_outcome(f: dict) -> dict | None:
    """The outcome a blocking call in async code must be given when its duration is assumed: a Fixed one written in the
    async function, or (an older CLI) a possible fix reached through a helper; or an older event-loop flag of a call with
    no stand-in. None when it stands."""
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    cl = f.get("calls") if isinstance(f.get("calls"), dict) else {}
    lp = f.get("loop") if isinstance(f.get("loop"), dict) else {}
    if f.get("kind") == "loop" and o.get("reason") == "loop.blocking_flag_only":
        # an older event-loop flag of a call with no stand-in (the database, a lock, a heavy library): not replayed, right
        # at any load; file and tree work stay flags (kinds/loop/wide.py)
        from .kinds.loop import wide
        fams = set(lp.get("families") or [lp.get("family") or (o.get("evidence") or {}).get("family")]) - {None, ""}
        if not fams or not fams <= wide.GOOD_PRACTICE:
            return None
        ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
        return {**o, "reason": "good_practice", "evidence": {**ev, "replayed": False, "was": o.get("reason"),
                                                             "good_practice": {"words": wide.good_words(next(iter(fams)) if len(fams) == 1 else "")}}}
    if f.get("kind") != "calls" or cl.get("scenario") != "blocking_in_async":
        return None
    ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
    fixed = o.get("state") == "fixed" and _stated_duration(f, cl)
    hop = o.get("state") == "not_judged" and o.get("reason") == "needs_production_fact" and cl.get("reached")
    if not (fixed or hop):
        return None
    ms = cl.get("call_ms")
    keep = {k: v for k, v in ev.items() if k != "possible"}
    return {"state": "not_judged", "reason": "good_practice", "from": o.get("from") or "sandbox",
            "evidence": {**keep, "verified": True, "assumed": True, "sized_by": "stated duration", "was": o.get("reason"),
                         "good_practice": {"words": f"keeps the event loop free while the call runs (replayed at a stated {float(ms or 0):g} ms, "
                                                    "same results); right at any duration"}},
            "next_step": "move the call off the event loop"}


def possible_words(f: dict) -> str:
    """The measured threshold and the question that would settle it, in the kind's own words ('' when not a possible fix)."""
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    if not is_possible(o):
        return ""
    ev = o.get("evidence") or {}
    if isinstance(ev.get("possible"), dict) and ev["possible"].get("words"):
        return str(ev["possible"]["words"])
    if o.get("reason") == LOOP_ASSUMED:
        w = ev.get("worth") or {}
        mf = w.get("matters_from") or {}
        at = ", ".join(f"{float(v):,.2f} ms at {int(k):,}" for k, v in (w.get("saved_ms_at") or {}).items())
        return (("one batched write, same end state" if f.get("write") else "one batched read, same rows per item") + f": saves {float(w['saved_per_item_ms']):.3f} ms per item ({at} items)"
                + (f", matters from about {int(mf['items']):,} items" if mf.get("items") else "") + "; how many items the loop sees is not known")
    k = ev.get("rows_per_key") or {}
    if k:
        return (f"reads less from about {int(k.get('matters_from_rows') or k.get('rows') or 0):,} rows per {k.get('column')}; "
                "how many rows one key has is not known")
    mf = ev.get("matters_from") if isinstance(ev.get("matters_from"), dict) else {}
    if mf.get("unit") == "characters" and mf.get("chars"):
        return f"saves time from about {int(mf['chars']):,} characters; the real size is not known"
    if ev.get("matters_from_size"):
        return f"stalls the loop from about {_size(ev['matters_from_size'])}; the real size is not known"
    if mf.get("words"):
        return f"{mf['words']}; the real size is not known"
    return "measured at a size nobody stated; the real size is not known"


def kind_outcome(f: dict, settings: dict | None = None) -> dict | None:
    """The outcome a Fixed finding must be given instead, or None when it stands."""
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    if o.get("state") != "fixed":
        return None
    cfg = settings or {}
    ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
    kind = f.get("kind")
    src = o.get("from") or "sandbox"
    floor = float(cfg.get("negligible_saved_ms", NEGLIGIBLE_MS))
    if kind == "calls":
        cl = f.get("calls") if isinstance(f.get("calls"), dict) else {}
        if cl.get("scenario") == "no_timeout":
            return timeout_guard(o, cl)
    if kind == "regex" and (f.get("regex") or {}).get("check") in SIZED_CHECKS:
        sb = (f.get("proof") or {}).get("sized_by") if isinstance(f.get("proof"), dict) else None
        if not isinstance(sb, dict) or sb.get("source") not in ("note", "code"):
            sb = sb if isinstance(sb, dict) else {}
            return {"state": "not_judged", "reason": "needs_production_fact", "from": src,
                    "evidence": {k: v for k, v in {**ev, "verified": True, "assumed": True, "sized_by": sb.get("source") or "test sizes",
                                                   "question": sb.get("question") or "", "about": sb.get("about") or ""}.items()
                                 if k not in ("saved_ms", "at_chars")},
                    "next_step": "say_how_long_the_texts_are"}
    if kind == "loop" and ((f.get("proof") or {}).get("sized_by") or {}).get("source") == "default":
        sb, lp = f["proof"]["sized_by"], f.get("loop") if isinstance(f.get("loop"), dict) else {}
        mf = lp.get("matters_from") or {}
        return {"state": "not_judged", "reason": "needs_production_fact", "from": src,
                "evidence": {**ev, "verified": True, "assumed": True, "sized_by": "default", "question": sb.get("question") or "",
                             "about": sb.get("about") or "", "matters_from_size": mf.get("size"), "matters_from_measured": bool(mf.get("measured")),
                             "possible": loop_possible(lp.get("call_ms"), sb.get("judged_at"), mf)},
                "next_step": "say how large they get (codecop learn expect --body-bytes), or state a limit in the code"}
    if kind == "dbshape" and o.get("reason") in ("dbshape.count_in_database_verified", "dbshape.aggregate_in_database_verified") \
            and isinstance(ev.get("keys_examined"), list):
        # MongoDB: time is whole milliseconds and never decides; documents + index keys examined are exact counts
        docs, keys = list(ev.get("read_rows") or [None, None]), ev["keys_examined"]
        got = [_num(x) for x in docs[:2] + keys[:2]]
        if len(got) == 4 and None not in got:
            before, after = got[0] + got[2], got[1] + got[3]
            if before and after >= TIME_MOVED * before:
                return {"state": "nothing_to_gain", "reason": "negligible_gain", "from": src,
                        "evidence": {**ev, "verified": True, "was": o.get("reason"),
                                     "worth": {"words": f"documents and index keys examined did not move: {before:g} -> {after:g}"}}}
    elif kind == "dbshape" and o.get("reason") in ("dbshape.count_in_database_verified", "dbshape.aggregate_in_database_verified"):
        ms = ev.get("duration_ms") if isinstance(ev.get("duration_ms"), list) and len(ev["duration_ms"]) == 2 else None
        b, a = (_num(ms[0]), _num(ms[1])) if ms else (None, None)
        if b is not None and a is not None and (b - a < floor or a >= TIME_MOVED * b):
            return {"state": "nothing_to_gain", "reason": "negligible_gain", "from": src,
                    "evidence": {**ev, "verified": True, "was": o.get("reason"),
                                 "worth": {"saved_ms": round(b - a, 3), "thresholds": {"negligible_saved_ms": floor},
                                           "words": f"the time did not move: {b:g} -> {a:g} ms"}}}
    if kind == "setup":
        pc = (f.get("setup") or {}).get("per_call") if isinstance(f.get("setup"), dict) else None
        saved = _num((pc or {}).get("saved_ms"))
        if saved is not None and saved < floor and not (f.get("setup") or {}).get("in_loop"):
            return {"state": "nothing_to_gain", "reason": "negligible_gain", "from": src,
                    "evidence": {**ev, "verified": True, "was": o.get("reason"),
                                 "worth": {"saved_ms": saved, "thresholds": {"negligible_saved_ms": floor}, "words": f"saves {saved:.2f} ms per call"}}}
    return None


# --- statement findings -----------------------------------------------------------------------------------------------------

def _win(f: dict) -> dict:
    return next((v for v in f.get("variants") or [] if isinstance(v, dict) and v.get("verdict") == "win"), {})


def rows_per_key(f: dict) -> dict | None:
    """{rows, column, table} when the baseline already narrows to one key through an existing index and still reads `rows`
    rows for it, on generated data whose sizes are estimates: the rows one key has are an assumption."""
    if ((f.get("evidence") or {}).get("table_rows") or "") != "agent estimate":
        return None
    w = ((f.get("outcome") or {}).get("evidence") or {}).get("worth") or {}
    rr = w.get("rows_read") or []
    if not rr or not _num(rr[0]):
        return None
    for a in f.get("access") or []:
        for flt in a.get("filters") or []:
            if flt.get("op") == "eq" and flt.get("key") == "used" and flt.get("indexes"):
                return {"rows": int(rr[0]), "column": flt.get("column"), "table": a.get("table")}
    return None


def query_outcome(f: dict, settings: dict | None = None) -> dict | None:
    """The outcome a Fixed statement finding must be given instead, or None when it stands (it may gain `evidence.assumes`)."""
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    if o.get("state") != "fixed" or (f.get("kind") or "query") != "query":
        return None
    cfg = settings or {}
    ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
    keep = {"sql_from": o["sql_from"]} if o.get("sql_from") else {}
    v = _win(f)
    w = ev.get("worth") or {}
    saved = _num(w.get("projected_saved_ms")) or _num(w.get("saved_ms"))
    parts = sorted(set(PART.findall(str(f.get("original_sql") or ""))))
    base, var = str(f.get("baseline_sql") or f.get("original_sql") or ""), str(v.get("sql") or "")
    gone = dropped_tables(base, var) if parts and v.get("kind") == "rewrite" and var.strip() else []
    if gone:
        return {"state": "not_judged", "reason": "sameness_not_shown", "from": "sandbox", **keep,
                "evidence": {**ev, "run_time_parts": parts[:6], "dropped_tables": gone[:4], "conditional": True, "verified_reads": True,
                             "why": (f"the statement is assembled with run-time parts ({', '.join(parts[:4])}) that were taken as empty; "
                                     f"they may name {', '.join(gone[:3])}, which the rewrite drops, so it was compared only for the case "
                                     "with none set. At most a conditional fix: keep the join only when a part needs it")}}
    wr = f.get("write") if isinstance(f.get("write"), dict) else {}
    origin = f.get("origin") if isinstance(f.get("origin"), dict) else {}
    limit = float(cfg.get("rare_path_saved_ms", 100))
    if wr.get("kind") == "delete" and not wr.get("in_loop") and origin.get("kind") not in ("job", "consumer", "workflow", "activity") \
            and saved is not None and saved < limit:
        return {"state": "nothing_to_gain", "reason": "rare_path", "from": "sandbox", **keep,
                "evidence": {**ev, "verified": True, "rare": {"words": "a DELETE outside any loop: it runs when something is deleted, "
                                                              f"and saves {saved:.1f} ms then", "signal": "delete"}}}
    k = rows_per_key(f)
    if k:
        most = int(cfg.get("plausible_rows_per_key", PLAUSIBLE_ROWS_PER_KEY))
        floor = float(cfg.get("negligible_saved_ms", NEGLIGIBLE_MS))
        m = _num(w.get("saved_ms"))
        frm = int(k["rows"] * floor / m) + 1 if m and m > floor else None
        k = {**k, "assumed": True, **({"matters_from_rows": frm} if frm else {}),
             "words": f"assumes about {k['rows']:,} rows for one {k['column']} (generated data, not production)"
                      + (f"; it matters from about {frm:,} rows per {k['column']}" if frm else "")}
        if most and k["rows"] > most:
            return {"state": "not_judged", "reason": "sandbox_unlike_production", "from": "sandbox", **keep,
                    "evidence": {**ev, "rows_per_key": {**k, "plausible": most}, "verified_reads": True,
                                 "why": f"the saving {k['words']}"}}
        ev["rows_per_key"] = k
        if isinstance(w.get("words"), str) and "assumes about" not in w["words"]:
            w["words"] = f"{w['words']}; {k['words']}"
    return None


def apply_queries(findings: list[dict], settings: dict | None = None) -> int:
    """`query_outcome` in place on the statement findings; returns how many were changed."""
    n = 0
    for f in findings or []:
        if not isinstance(f, dict):
            continue
        got = query_outcome(f, settings)
        if got is not None:
            f["outcome"] = got
            n += 1
    return n


def same_index(findings: list[dict]) -> int:
    """A policy finding whose fix is an index that a proven statement finding proposes too (same table, same leading
    columns) is that finding's fix, not a second one: nothing_to_gain / negligible_gain with `same_fix_as`. Returns how many."""
    import re
    from .fixgroups import fix_of, proof_state
    have = {}
    for f in findings or []:
        if isinstance(f, dict) and (f.get("kind") or "query") == "query" and proof_state(f) == "proven":
            fx = fix_of(f)
            if fx and fx.get("index"):
                _, _, table, cols = (fx["index"].split("|") + ["", "", "", ""])[:4]
                have.setdefault(table, []).append((cols.split(","), f.get("finding") or f.get("id")))
    n = 0
    for f in findings or []:
        o = f.get("outcome") if isinstance(f, dict) and isinstance(f.get("outcome"), dict) else {}
        after = str((f.get("fix") or {}).get("after") or "") if isinstance(f, dict) else ""
        if f.get("kind") != "rls" or o.get("state") != "fixed" or (f.get("fix") or {}).get("change") != "add_index":
            continue
        m = re.search(r"\bON\s+([\w\".]+)\s*\(([^)]*)\)", after, re.I)
        if not m:
            continue
        table = m.group(1).replace('"', "").rsplit(".", 1)[-1].lower()
        cols = [c.strip().replace('"', "").lower() for c in m.group(2).split(",") if c.strip()]
        hit = next((fid for have_cols, fid in have.get(table, []) if have_cols[:len(cols)] == cols), None)
        if hit:
            f["outcome"] = {"state": "nothing_to_gain", "reason": "negligible_gain", "from": o.get("from") or "sandbox",
                            "evidence": {**(o.get("evidence") or {}), "verified": True, "same_fix_as": hit,
                                         "worth": {"words": f"the same index as {hit} proposes: one fix, counted there"}}}
            f["status"], f["severity"] = "unverified", "low"
            n += 1
    return n
