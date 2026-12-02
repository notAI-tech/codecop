"""Which statements the scan proves again at the larger scale after its first look, and why.

`codecop scan` measures every statement first at the small scale (the baseline pass: [baseline] scales of
[baseline] max_rows), free and fast. Only a statement that showed something there is loaded and measured again at the
scan's largest scale (`--max-rows`, scale 1): a variant (a rule's, an advisor's, an earlier agent answer's) that ran and
either won (the proof that it holds on the larger table, the "grows with the table" evidence beside the small scale) or
did not win yet (a rewrite or an index can win only once the table is large; a statement cheap on the small table may not
be on the large one). A statement with no variant that ran, or one the sandbox could not run, has nothing to prove
there: its outcome is the first look's. The small scale's records are kept as they
were measured (_merge_follow_up_scales), so the proof measures the larger scale only.

What the agent answered in this run is a separate set (cli._asked_findings): its statements were not in the first look.
A scan that asked nothing (free, --no-agent) has no such set: a rank.json an earlier scan left in the out dir is not an
answer of this run.

Settings under `[scan]`: prove_at_larger_scale (default true; false: no proof pass after a free first look, as before
this module). Nothing here starts a sandbox.
"""

from __future__ import annotations

NOT_PROVEN = ("not_judged",)                 # the sandbox could not run it: nothing showed
NOT_RUN = ("failed", "not_run", "error")     # a variant whose setup or run failed showed nothing


def showed_something(first_bench: dict | None) -> dict[str, str]:
    """finding -> why it is proven at the larger scale, from the first look's bench.json (its largest scale)."""
    scales = (first_bench or {}).get("scales") or []
    if not scales:
        return {}
    outcomes = (first_bench or {}).get("outcomes") or {}
    out: dict[str, str] = {}
    for rec in scales[-1].get("findings") or []:
        f = rec.get("finding")
        if not f or rec.get("not_benchmarked") or not (rec.get("baseline") or {}).get("ok"):
            continue
        ran = [v for v in rec.get("variants") or [] if v.get("verdict") and v.get("verdict") not in NOT_RUN]
        if not ran:
            continue
        state = (outcomes.get(f) or {}).get("state")
        if not state or state in NOT_PROVEN:
            continue
        # "nothing to gain" too: cheap on the small table is not cheap on the large one, where a variant may win
        out[f] = "won at the small scale" if state == "fixed" else "a variant ran and did not win at the small scale"
    return out


def describe(chosen: dict[str, str]) -> str:
    """The stage's label: how many statements and why."""
    won = sum(1 for why in chosen.values() if why.startswith("won"))
    return (f"5/7 prove at the larger scale ({len(chosen)} statement(s) whose first look showed something: "
            f"{won} won, {len(chosen) - won} with a variant that did not win yet)")
