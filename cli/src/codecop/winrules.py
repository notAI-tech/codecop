"""The rules a verified win must pass before it is called one, whatever produced it (agent variant, yes/no form, shape
rule, outbound-call fix). Each rule reads only what the finding already carries, so the same check runs in the report
and on a saved findings.json (a replay of the judging stage, no sandbox).

  row lock         a rewrite that drops or changes FOR UPDATE / FOR SHARE / FOR NO KEY UPDATE / FOR KEY SHARE, SKIP
                   LOCKED or NOWAIT (or MySQL's LOCK IN SHARE MODE) is rejected: the lock is part of what the code does
  yes/no callers   the EXISTS / LIMIT form is a win only when every caller found only tests the result (truthiness, a
                   count against a small number); one caller that uses the rows, or a use not followed, and it is not
  row count only   a LIMIT without ORDER BY compares only the row count. That stands only for the statement's own text
                   with an access-path change, and only when nothing in it orders rows (an ORDER BY in a subquery or CTE
                   decides which rows come back). Otherwise the rows themselves must match
  calls            faster only by more calls in flight or more connections opened ([calls] loop_max_rise): suggested
                   (calls.fix_raises_concurrency), never Fixed. One client built per call (not per item) that saves under
                   `client_matters_ms` without the simulated round trip is too small to matter. A call without a timeout
                   in a runtime that gives up by itself (documented) is flagged, not Fixed
  assumed size     results in memory or a regex judged at a size nobody stated (a default): not judged, the size is asked
  batched write    judged on the total time as well: a batched form slower in total is a trade-off, not a win
  trigram insert   a trigram index's measured insert cost above `[bench] insert_cost_max_time_ratio` is a trade-off
                   (the statement indexes keep their own limit, weighed by the table's measured size: worth.py)
  precision        precision.py: a call without a timeout is a flag, a saving at an assumed text length is not judged, a
                   saving that is a small share of its call or under the floor is a low value fix
  one-column index a substring index measured on one column while the statement ORs the search with other columns is not
                   proven (the statement's own plan was not measured)
  0-row write      a write that changed no row where it was measured compared no row and planned a write with nothing
                   to do: not judged, never a win (writebench, report's changed_rows)
  heavy run only   a variant measured on the typical and the heavy run (bench.combined_verdict) that reads no less on the
                   typical run and less only on the heavy one: no change, not a win (the typical run is what most calls
                   pay; the saving on the heavy run stays in the reason)
"""

from __future__ import annotations

import re

STRINGS = re.compile(r"'(?:[^']|'')*'")
LOCK = re.compile(r"\bFOR\s+(?:NO\s+KEY\s+UPDATE|KEY\s+SHARE|UPDATE|SHARE)\b(?:\s+OF\s+[\w\".]+(?:\s*,\s*[\w\".]+)*)?"
                  r"(?:\s+(?:NOWAIT|SKIP\s+LOCKED))?|\bLOCK\s+IN\s+SHARE\s+MODE\b", re.I)
ORDER = re.compile(r"\bORDER\s+BY\b", re.I)
ROWS_ONLY = "row count only (LIMIT without ORDER BY)"       # bench.ROWS_ONLY
CHANGE_YES_NO = "EXISTS / LIMIT form"


def _code(sql: str) -> str:
    return STRINGS.sub("''", str(sql or ""))


def locks(sql: str) -> list[str]:
    """The row-locking clauses of a statement, normalized (spacing and case aside), in order."""
    return [" ".join(m.group(0).upper().replace('"', "").split()) for m in LOCK.finditer(_code(sql))]


def changes_locks(baseline_sql: str, variant_sql: str) -> bool:
    """True when the variant's text drops, adds or changes a row-locking clause of the statement."""
    if not variant_sql or not str(variant_sql).strip():
        return False
    return locks(baseline_sql) != locks(variant_sql)


def ordered(sql: str) -> bool:
    """An ORDER BY anywhere in the statement (a subquery, a CTE, a window): which rows a LIMIT keeps can depend on it."""
    return bool(ORDER.search(_code(sql)))


def _same_text(a: str, b: str) -> bool:
    return " ".join(str(a or "").split()).rstrip(";").strip() == " ".join(str(b or "").split()).rstrip(";").strip()


def count_is_enough(baseline_sql: str, variant_sql: str | None) -> bool:
    """A LIMIT without ORDER BY: comparing the row count stands for a same-output check only when the variant runs the
    statement's own text (an index or a layout change) and nothing in the statement orders rows."""
    return not ordered(baseline_sql) and (not variant_sql or _same_text(variant_sql, baseline_sql))


def yes_no_shown(proof: dict | None) -> bool:
    """Every caller found only tests the result: at least one testing caller, none using the rows or the count, none
    whose use was not followed (`callers_other`)."""
    p = proof if isinstance(proof, dict) else {}
    return int(p.get("callers_testing") or 0) > 0 and not int(p.get("callers_using_value") or 0) and not int(p.get("callers_other") or 0)


def heavy_only(typical_reason: str, heavy_reason: str) -> tuple[str, str]:
    """The verdict of a variant that reads no less on the typical run and less only on the heavy run: no change."""
    return "no_change", f"typical run: {typical_reason}; only the heavy run reads less ({heavy_reason}): no gain on the typical run"


LARGE_TENANT_ONLY = "worth it for large tenants"
LARGE_TENANT_SLOWER = "slower for a large tenant"


def large_tenant_label(typical: str | None, large: str | None) -> str:
    """The label of a variant measured on the typical run and again while one tenant owns most rows (tenantcurve.py).

    No win on the typical run and a win for the large tenant: "worth it for large tenants", which is never a win (the
    typical tenant gains nothing, as heavy_only says). A win on the typical run that the large tenant pays for (slower or
    mixed there): "slower for a large tenant", and the caller makes the win mixed. Anything else: no label."""
    if large == "win" and typical == "no_change":
        return LARGE_TENANT_ONLY
    if typical == "win" and large in ("slower", "mixed"):
        return LARGE_TENANT_SLOWER
    return ""


def two_run_check(v: dict) -> tuple[str, str] | None:
    """(verdict, reason) of a win measured on two runs that read less on the heavy run alone; None otherwise."""
    t, h = v.get("typical"), v.get("heavy")
    if v.get("verdict") == "win" and isinstance(t, dict) and isinstance(h, dict) and (t.get("verdict"), h.get("verdict")) == ("no_change", "win"):
        return heavy_only(str(t.get("reason") or ""), str(h.get("reason") or ""))
    return None


ZERO_ROW_WRITE = ("the write changed no row on the sandbox's data: its plan is that of a write with nothing to do, and the "
                  "final states compared no changed row: not shown")


def variant_check(baseline_sql: str, v: dict) -> tuple[str, str] | None:
    """(verdict, reason) a measured win must be demoted to, or None when it stands."""
    if v.get("verdict") != "win":
        return None
    if v.get("changed_rows") == 0:
        # a write measured while it changed nothing (writebench): no row was compared, and nothing says the saving holds
        # when it does change rows. Not judged (blockers: sameness_not_shown), never a win
        return "mixed", f"{v.get('reason') or 'reads less'}, but {ZERO_ROW_WRITE}"
    got = two_run_check(v)
    if got:
        return got
    sql = v.get("sql") if isinstance(v.get("sql"), str) else ""
    if sql and changes_locks(baseline_sql, sql):
        return "rejected", (f"the rewrite drops or changes the row lock ({', '.join(locks(baseline_sql)) or 'none'} -> "
                            f"{', '.join(locks(sql)) or 'none'}): the lock is part of what the code does")
    yn = v.get("yes_no") if isinstance(v.get("yes_no"), dict) else None
    if yn is not None or CHANGE_YES_NO in str(v.get("change") or ""):
        if not yes_no_shown(yn):
            n = int((yn or {}).get("callers_using_value") or 0) + int((yn or {}).get("callers_other") or 0)
            return "mixed", (f"the yes/no form reads less, but {n or 'some'} caller(s) use the rows or the count, not only whether "
                             "there are any: not shown to give every caller its answer")
    if v.get("compared") == ROWS_ONLY and not count_is_enough(baseline_sql, sql):
        return "mixed", ("only the row count was compared, and the "
                         + ("statement orders rows (an ORDER BY decides which rows the LIMIT keeps)" if ordered(baseline_sql)
                            else "variant is a rewrite") + ": the rows themselves were not shown to match")
    return None


def demote_variants(baseline_sql: str, variants: list[dict]) -> int:
    """Apply `variant_check` in place to findings.json's variants; returns how many wins were taken back."""
    n = 0
    for v in variants:
        got = variant_check(baseline_sql, v)
        if got is None:
            continue
        verdict, reason = got
        v.update(verdict=verdict, reason=reason, measured_verdict="win", **({"results_match": None} if verdict == "mixed" else {}))
        n += 1
    return n


# --------------------------------------------------------------------------- other kinds' outcomes

def _measures(f: dict) -> dict:
    p = f.get("proof") if isinstance(f.get("proof"), dict) else {}
    return {m.get("name"): m for m in p.get("measures") or [] if isinstance(m, dict)}


def calls_rise(f: dict, max_rise: float) -> dict:
    """{measure: [before, after]} of calls in flight or connections opened that rose more than `max_rise` times."""
    out = {}
    for name, key in (("peak_in_flight", "peak_in_flight"), ("connections_opened", "connections")):
        m = _measures(f).get(name) or {}
        b, a = m.get("before"), m.get("after")
        if isinstance(b, (int, float)) and isinstance(a, (int, float)) and a > max_rise * max(b, 1):
            out[key] = [b, a]
    return out


CLIENT_MATTERS_MS = 10.0     # kinds/calls/measure.py SETTINGS["client_matters_ms"]


def small_setup(cl: dict, floor: float | None = None) -> dict | None:
    """The worth of one client built per call (not per item of a loop) when it is too small to matter: what the measurement
    shows without the simulated round trip (the loopback runs) is under `floor` ms. The saving at the round trip is two of
    those round trips, a figure nobody stated for this upstream. None when it stands, or when loopback was not measured."""
    pc, g = cl.get("per_call") or {}, cl.get("gate") or {}
    lb, la = pc.get("loopback_before"), pc.get("loopback_after")
    once = g.get("per_item") is False or ("per_item" not in g and str(g.get("basis") or "").startswith("runs on every call of"))
    if not once or not isinstance(lb, (int, float)) or not isinstance(la, (int, float)):
        return None
    floor = float(pc.get("floor_ms") if pc.get("floor_ms") is not None else floor if floor is not None else CLIENT_MATTERS_MS)
    own = round(max(lb - la, 0.0), 2)
    if own >= floor:
        return None
    at = f"; the {pc['saved_ms']:.0f} ms at a {pc.get('rtt_ms') or 0:g} ms round trip is the simulated round trip, not this upstream's" \
        if isinstance(pc.get("saved_ms"), (int, float)) else ""
    return {"saved_ms": own, "at_round_trip_ms": pc.get("saved_ms"), "thresholds": {"client_matters_ms": floor},
            "words": f"one connection set-up saved per call: {own:.1f} ms measured without a network{at}"}


def kind_outcome(f: dict, settings: dict | None = None, inventory: dict | None = None) -> dict | None:
    """The outcome a Fixed finding of another kind must be given instead, or None when it stands."""
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    from . import precision
    good = precision.good_practice_outcome(f)       # a blocking call in async code at an assumed duration: Good practice
    if good is not None or o.get("state") != "fixed":
        return good
    cfg = settings or {}
    ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
    kind = f.get("kind")
    held = precision.kind_outcome(f, cfg)
    if held is not None:
        return held
    if kind == "calls":
        rise = calls_rise(f, float(cfg.get("loop_max_rise", 2.0)))
        if rise:
            ms = _measures(f).get("loop_wall_ms") or {}
            return {"state": "blocked", "reason": "calls.fix_raises_concurrency", "from": o.get("from") or "sandbox",
                    "evidence": {"trade_off": True, "verified": True, "costs": rise, "max_rise": float(cfg.get("loop_max_rise", 2.0)),
                                 "bound": ((f.get("proof") or {}).get("schedule") or {}).get("bound"),
                                 "loop_ms": [ms.get("before"), ms.get("after")], "was": o.get("reason")},
                    "next_step": "measure a lower bound (calls.loop_bound) or batch the calls"}
        cl = f.get("calls") if isinstance(f.get("calls"), dict) else {}
        if cl.get("scenario") == "no_timeout" and cl.get("own_limit_s"):
            # the runtime gives up by itself (documented, not measured here): a shorter timeout is a guard, not a proven fix
            return {"state": "not_judged", "reason": "calls.own_limit_flag_only", "from": o.get("from") or "sandbox",
                    "evidence": {**ev, "own_limit_s": cl["own_limit_s"]}, "next_step": "choose a timeout shorter than the runtime's own limit"}
        small = small_setup(cl, cfg.get("client_matters_ms")) if cl.get("scenario") == "client_per_call" else None
        if small:
            return {"state": "nothing_to_gain", "reason": "negligible_gain", "from": o.get("from") or "sandbox",
                    "evidence": {"verified": True, "was": o.get("reason"), "worth": small}}
    if kind in ("resultset", "regex") and ((f.get("proof") or {}).get("sized_by") or {}).get("source") == "default":
        # the saving was measured at a size nobody stated (a default): the size is the open question, not a win
        sb = f["proof"]["sized_by"]
        return {"state": "not_judged", "reason": "needs_production_fact", "from": o.get("from") or "sandbox",
                "evidence": {**ev, "assumed": True, "sized_by": "default", "question": sb.get("question") or "", "about": sb.get("about") or ""},
                "next_step": "say_how_many_rows_it_reads" if kind == "resultset" else "say_how_long_the_texts_are"}
    if kind == "dbshape" and o.get("reason") == "dbshape.batched_write_verified":
        one, total = ev.get("single_ms"), ev.get("batched_total_ms")
        if isinstance(one, (int, float)) and isinstance(total, (int, float)) and total > precision.TIME_MOVED * one:
            return {**o, "state": "blocked", "reason": "dbshape.batched_write_slower_total",
                    "evidence": {**ev, "trade_off": True}, "next_step": "weigh_total_time"}
    if kind == "dbshape" and o.get("reason") in ("dbshape.trigram_index_verified", "dbshape.fulltext_index_verified"):
        limit = float(cfg.get("insert_cost_max_time_ratio", 1.5))
        ratio = ev.get("insert_ratio")
        if isinstance(ratio, (int, float)) and ratio > limit:
            return {**o, "state": "blocked", "reason": o["reason"].replace("_index_verified", "_costs_inserts"),
                    "evidence": {**ev, "trade_off": True, "insert_limit": limit}, "next_step": "weigh_insert_cost"}
        if o.get("reason") == "dbshape.fulltext_index_verified":
            return None
        from .shapes.substring import ored_with
        other = ored_with(f.get("places") or [f.get("site") or {}], str((f.get("site") or {}).get("symbol") or "").split(".")[-1], inventory)
        if other:
            return {**o, "state": "not_judged", "reason": "dbshape.trigram_or_other_columns",
                    "evidence": {**ev, "ored_with": other[:6]}, "next_step": "measure_the_statement_plan"}
    return None


def apply_kinds(findings: list[dict], settings: dict | None = None, inventory: dict | None = None) -> int:
    """`kind_outcome` in place on findings.json's findings; returns how many were changed."""
    from . import precision
    n = 0
    for f in findings or []:
        if not isinstance(f, dict) or (f.get("kind") or "query") == "query":
            continue
        got = kind_outcome(f, settings, inventory)
        if got is not None:
            f["outcome"] = got
            if got.get("state") != "fixed":
                f["status"] = "unverified"
                if got.get("reason") in precision.DEMOTED:
                    f["severity"] = "low"
            n += 1
    return n
