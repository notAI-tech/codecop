"""The yes/no proofs (yesno.json) in the findings: a proven EXISTS / LIMIT form is the finding's verified variant.

yesno.py proves, in the sandbox, that the EXISTS / LIMIT form of a read whose result the code only tests gives the code's
yes/no answer, with rows and on empty tables, and reads less. That proof is about one call site. Before the report is
built (report.build_findings) it is put where the rest of the report reads verdicts from:

  the finding of the statement it ran   (yesno.json `finding`): the yes/no form becomes one more variant of that
                                         candidate, with its sandbox measurement in bench.json's record at the scale the
                                         proof was measured at (in memory: no stage file is rewritten). From there on it
                                         is an ordinary verified rewrite: the four states, worth (negligible at this
                                         size), fix groups, the console and the bundle all see it.
  every candidate at the same call site (an agent's finding of the same code): `yes_no_proof` on the candidate. Its own
                                         count -> EXISTS variant, which returns other rows by design, is then not "fix
                                         changes results": blockers.py takes it as verified when it is the yes/no form of
                                         the statement (`promote`).

The change is for the callers that only test the result: a caller that uses the count or the rows keeps the statement
(`callers_using_value`), and the variant says so in its trade-offs.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import yesno

CHANGE = "EXISTS / LIMIT form for the callers that only test the result"


def load(out_dir: Path) -> dict | None:
    try:
        return json.loads((Path(out_dir) / yesno.FILE).read_text())
    except (OSError, ValueError):
        return None


def proofs(doc: dict | None) -> dict[str, dict]:
    """call-site id -> the yes/no entry that proved its form (state fixed)."""
    out: dict[str, dict] = {}
    for e in (doc or {}).get("sites") or []:
        if (e.get("outcome") or {}).get("state") == "fixed" and e.get("site_id") and e.get("variant") and e.get("result"):
            out.setdefault(str(e["site_id"]), e)
    return out


def proof_of(e: dict) -> dict:
    """What a finding carries of a yes/no proof: no statement text, the answers compared and the reads."""
    r = e.get("result") or {}
    return {"id": e.get("id"), "rule": (e.get("variant") or {}).get("rule"), "k": e.get("k"),
            "callers_testing": int(e.get("callers_testing") or 0), "callers_using_value": int(e.get("callers_using_value") or 0),
            "callers_other": int(e.get("callers_other") or 0),
            "with_rows": r.get("with_rows"), "empty_tables": r.get("empty_tables"),
            "before": {k: (r.get("before") or {}).get(k) for k in ("read_rows", "read_bytes", "duration_ms")},
            "after": {k: (r.get("after") or {}).get(k) for k in ("read_rows", "read_bytes", "duration_ms")},
            "fraction": r.get("fraction")}


def _tradeoff(e: dict) -> list[str]:
    n = int(e.get("callers_using_value") or 0)
    t = int(e.get("callers_testing") or 0)
    if n:
        return [f"only for the {t} caller(s) that test the result; {n} caller(s) use the value and keep the statement"]
    return [f"every caller that reads it ({t}) only tests the result"]


def _pct(x: float) -> str:
    return "under 0.1%" if x < 0.001 else f"{x:.1%}" if x < 0.1 else f"{x:.0%}"


def _bench_variant(index: int, e: dict, base: dict) -> dict | None:
    """The bench.json record of the yes/no form, against the bench's own baseline at that scale; None when it does not
    read less there by the bench's measure (bench.WIN_RATIO)."""
    from .bench import WIN_RATIO
    after = (e.get("result") or {}).get("after") or {}
    if not after.get("ok"):
        return None
    b_rows, b_bytes = float(base.get("read_rows") or 0), float(base.get("read_bytes") or 0)
    rows_r = (float(after.get("read_rows") or 0) / b_rows) if b_rows else None
    bytes_r = (float(after.get("read_bytes") or 0) / b_bytes) if b_bytes else None
    deciding = bytes_r if bytes_r is not None else rows_r
    if deciding is None or deciding > WIN_RATIO:
        return None
    reason = (f"the yes/no form gives the code's answer with rows and on empty tables and reads "
              + (f"{_pct(rows_r)} of the rows" if rows_r is not None else "")
              + (" and " if rows_r is not None and bytes_r is not None else "") + (f"{_pct(bytes_r)} of the bytes" if bytes_r is not None else ""))
    ms = float(after.get("duration_ms") or 0)
    # the time is compared only with the baseline the proof measured in its own run and session: the bench's baseline was
    # measured in another run, and a sub-millisecond time from two runs says nothing about which is faster. The reads are
    # the same statement on the same data either way. (`baseline` here is what report.py compares this variant with.)
    own = (e.get("result") or {}).get("before") or {}
    same_run = {**base, "duration_ms": float(own["duration_ms"]), "time_from": "the yes/no proof's own run"} \
        if own.get("duration_ms") is not None else {**base, "duration_ms": None, "time_from": "not measured in the proof's run"}
    return {"index": index, "baseline": same_run, "kind": "rewrite", "setup_error": "", "storage_delta_bytes": 0, "setup_s": 0.0, "verdict": "win",
            "reason": reason, "compared": "the yes/no answer the callers compute, with rows and on empty tables", "results_match": True,
            "measurement": {"ok": True, "error": "", "read_rows": int(after.get("read_rows") or 0),
                            "read_bytes": int(after.get("read_bytes") or 0), "result_rows": 1, "memory_bytes": 0,
                            "duration_ms": ms, "runs": [ms], "selected_parts": 0, "selected_marks": 0, "total_marks": 0}}


def attach(rank: dict | None, bench: dict | None, doc: dict | None) -> dict:
    """Put the proofs of `doc` (yesno.json) into `rank`'s candidates and `bench`'s records, in place. Returns counts:
    {variants: yes/no forms added as verified variants, sites: candidates that carry a proof}."""
    got = proofs(doc)
    counts = {"variants": 0, "sites": 0}
    if not got or not rank:
        return counts
    scales = (bench or {}).get("scales") or []
    for cand in rank.get("candidates") or []:
        e = got.get(str(cand.get("id")))
        if e is None or isinstance(cand.get("write"), dict):
            continue
        cand["yes_no_proof"] = proof_of(e)
        counts["sites"] += 1
        if e.get("finding") != cand.get("finding") or any(v.get("yes_no") for v in cand.get("variants") or []):
            continue
        # the largest scale the finding was measured at (not carried there): the proof must be from that scale
        rec = None
        for s in scales:
            f = next((x for x in s.get("findings") or [] if x.get("finding") == cand["finding"]), None)
            if f is not None and "carried_from" not in f:
                rec = (s, f)
        if rec is None:
            continue
        s, f = rec
        frac = (e.get("result") or {}).get("fraction")
        n = len(cand.get("variants") or [])
        if frac is not None and abs(float(s.get("fraction") or 0) - float(frac)) > 1e-9:
            continue
        if not (f.get("baseline") or {}).get("ok") or len(f.get("variants") or []) != n:
            continue
        bv = _bench_variant(n, e, f["baseline"])
        if bv is None:
            continue
        v = e["variant"]
        cand["variants"] = list(cand.get("variants") or []) + [{
            "kind": "rewrite", "sql": v["sql"], "setup_sql": [], "change": CHANGE,
            "rationale": "The code only tests whether rows are there; the yes/no form stops at the first rows it needs.",
            "tradeoffs": _tradeoff(e), "same_results": True, "yes_no": proof_of(e)}]
        f["variants"] = list(f.get("variants") or []) + [bv]
        counts["variants"] += 1
    return counts


_ALIAS = re.compile(r"\)\s*(?:AS\s+)?[\w\"`]+\s*$", re.I)


def _norm(sql: str) -> str:
    s = re.sub(r"\s+", " ", str(sql or "").strip().rstrip(";")).lower()
    s = _ALIAS.sub(")", s)
    return s.replace("count(1)", "count(*)").replace("count()", "count(*)")


def is_yes_no_form(cand: dict, sql: str, engine: str) -> bool:
    """`sql` is the yes/no form (yesno.variant) of the candidate's statement, output names aside."""
    base = cand.get("baseline_sql") or ""
    for k in sorted({1, int((cand.get("yes_no_proof") or {}).get("k") or 1)}):
        v, _ = yesno.variant(base, engine, k)
        if v and _norm(v["sql"]) == _norm(sql):
            return True
    return False


def promote(engine: str, cand: dict, variants: list[dict]) -> int:
    """A candidate with a yes/no proof at its call site: its own variants that are the yes/no form of its statement, and
    read less, are verified (the answer was compared with rows and on empty tables by the yes/no proof). In place on
    findings.json's variants; returns how many."""
    proof = cand.get("yes_no_proof")
    from .winrules import yes_no_shown
    if not proof or not yes_no_shown(proof):
        return 0        # a caller uses the rows or the count: the yes/no form is not every caller's answer
    n = 0
    for v in variants:
        if v.get("yes_no") or v.get("verdict") != "mixed" or v.get("results_match") is True:
            continue
        if not is_yes_no_form(cand, v.get("sql") or "", engine):
            continue
        last = (v.get("scales") or [None])[-1] or {}
        b, a = last.get("baseline") or {}, last.get("variant") or {}
        from .bench import WIN_RATIO
        bb, ab = float(b.get("read_bytes") or 0), float(a.get("read_bytes") or 0)
        if not bb or ab / bb > WIN_RATIO:
            continue
        v.update(verdict="win", results_match=True, same_results=True, yes_no=proof,
                 compared="the yes/no answer the callers compute, with rows and on empty tables (yes/no proof " + str(proof.get("id")) + ")",
                 reason=f"the yes/no form gives the code's answer and reads {_pct(ab / bb)} of the bytes",
                 tradeoffs=list(v.get("tradeoffs") or []) + _tradeoff(proof))
        n += 1
    return n
