"""More reading passes while the budget lasts.

A full scan's code passes (database hunt, general hunt, checklist) run once each over the reading plan (huntplan: the
entry points' own files) and can leave most server files unread with much of the budget unspent. After the planned
steps, while money is left, more passes read the server files no code pass opened, best first (entry-point files and
the reading plan's, then files with call sites, then files using a database or HTTP library, then the rest), each pass
over files not read before: general hunt, checklist, then the database hunt while files with call sites are left. They
stop when every server file is read, when the budget does not cover one more pass (the middle of its estimate), at
`[hunt] more_passes`, or when they stop paying off: a kind of pass stops after `[hunt] more_stop_after` passes of its
own in a row found no new lead rated worth doing (the rating the provers' `prove_matters` take; a pass's proofs come
after all passes, so its leads' rating is the signal known in time), and the passes stop when every kind has. Their leads join the others (proofs, the likely tier's reviews) within what is left.
Whole-repository scans only: a pull request or an area step reads its own scope (huntscope, sizeplan).
What they did is kept in read_more.json; the coverage says why files stay unread (the pass limit, the budget).
Settings: `[hunt] more_passes` (0: none), `more_pass_files` (files one pass lists), `more_stop_after` (0: off).
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from . import livescan

FILE = "read_more.json"
ORDER = ("general", "checklist", "hunt")
STEP = {"general": "hunt_general", "checklist": "hunt_checklist", "hunt": "hunt"}


def _load(path: Path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def load(out_dir: Path) -> dict | None:
    doc = _load(Path(out_dir) / FILE)
    return doc if isinstance(doc, dict) else None


def todo(root: Path, out_dir: Path) -> dict | None:
    """{files: the server files no code pass read or cited, best first; sites: those with call sites; total; read} or
    None (the repository is not on this machine)."""
    from . import coverage_checked as cc, huntplan
    inv = _load(Path(out_dir) / "inventory.json") or {}
    sf = cc.server_files(Path(root), inv) if root is not None else None
    if sf is None:
        return None
    reads = cc.hunt_reads(Path(out_dir), Path(root))
    read_any = set().union(*(r["files"] for r in reads.values() if r["ran"])) if reads else set()
    files = sf["files"]
    sites = Counter(s.get("file") for s in inv.get("call_sites") or [] if not s.get("is_test") and s.get("role") != "test")
    plan = {r["file"]: i for i, r in enumerate(huntplan.plan(huntplan._inventory(out_dir)))}
    eps = {e.get("file") for e in inv.get("entry_points") or [] if e.get("kind") != "test"}

    from .rank import ONE_OFF_PATH, RUNS_ONCE_PATH

    def size(f: str) -> int:
        try:
            return (Path(root) / f).stat().st_size
        except OSError:
            return 0

    from . import ledger
    changed = ledger.changed_files(out_dir, Path(root))     # read by an earlier scan and changed since: first

    def rank(f: str) -> tuple:
        # code that runs once (migrations, scripts) last; within a group the larger file first (more code per open)
        group = -1 if f in changed else 4 if RUNS_ONCE_PATH.search(f) or ONE_OFF_PATH.search(f) else 0 if f in plan or f in eps else 1 if sites[f] \
            else 2 if files[f]["db"] or files[f]["http"] else 3
        return (group, plan.get(f, len(plan)), -sites[f], -size(f), f)
    left = sorted((f for f in files if f not in read_any), key=rank)
    return {"files": left, "sites": [f for f in left if sites[f]], "total": len(files), "read": len(files) - len(left)}


def _middle(run, step: str) -> float:
    lo, hi = run.estimator.range(step, 1)
    return round((lo + hi) / 2, 2)


def whole_scan(out_dir: Path) -> bool:
    from . import huntscope, sizeplan
    return huntscope.load(Path(out_dir)) is None and sizeplan.scope(Path(out_dir)) is None


def plan_for(root: Path, out_dir: Path, estimator, budget_usd: float | None, p: dict, planned: int) -> str:
    """The plan's line (also kept in the plan as `reading_more`): the reading passes this budget buys after the planned
    steps and about how many server files all of them read (est.). `planned`: the plan's reading passes."""
    from . import cli, hunt
    if budget_usd is None or not whole_scan(out_dir):
        return ""
    try:
        h = hunt.settings_of(cli.load_config(root))
    except ValueError:
        return ""
    t = todo(root, out_dir)
    if not t or not t["total"]:
        return ""
    limit, per_files = int(h["more_passes"]), max(int(h["more_pass_files"]), 1)
    per = max((sum(estimator.range("hunt_general", 1)) + sum(estimator.range("hunt_checklist", 1))) / 4, 0.01)
    left = float(budget_usd) - budget_expected(p)
    unread = max(len(t["files"]) - planned * per_files, 0)
    k = min(limit, max(int(left // per), 0), -(-unread // per_files))
    reads = min(t["total"], t["read"] + (planned + k) * per_files)
    p["reading_more"] = {"passes": k, "limit": limit, "per_pass_usd": round(per, 2), "server_files": t["total"], "reads": reads}
    return (f"  reading           {planned} planned pass(es), then {k} more with what is left (est. ${per:,.2f} each, at most "
            f"[hunt] more_passes {limit}): reads about {reads} of {t['total']} server files (est.)")


def budget_expected(p: dict) -> float:
    """What the plan's steps and its review reserve are expected to spend (the middle of the estimate)."""
    from .budget import expected_spend
    return expected_spend(p) + float(p.get("reserve_high_usd") or 0.0)


def _leads(out_dir: Path) -> set:
    from . import hunt
    return {(ld.get("id"), ld.get("title")) for ld in (hunt.load(out_dir) or {}).get("leads") or []}


def worth(out_dir: Path, before: set, h: dict, g: dict) -> int:
    """The leads hunt.json gained since `before` rated worth doing: the rating a prover takes (`[hunt] prove_matters`, or
    `general_prove_matters` for the general, checklist and finder leads)."""
    from . import hunt, prover
    new = [ld for ld in (hunt.load(out_dir) or {}).get("leads") or [] if (ld.get("id"), ld.get("title")) not in before]
    return sum(1 for ld in new if prover.matters_ok(ld, h if ld.get("pass") != "general" else
                                                    {"prove_matters": g.get("general_prove_matters") or "worth_doing"}))


def dry(done: list, n: int) -> bool:
    """The last `n` passes (n > 0) each found no new lead rated worth doing (a pass stored before this rule counts as not dry)."""
    return n > 0 and len(done) >= n and all(p.get("worth") == 0 for p in done[-n:])


@livescan.passing("code", "more", "Reading more of the code")     # the scan page's pass (livescan.py)
def stage(root: Path, out_dir: Path, agent: str, log, run=None) -> int:
    """The reading passes after the planned steps (module docstring). Returns the new leads they found."""
    from . import budget, checklist, cli, generalcli, generalhunt, hunt
    run = run or cli.RUN
    if run is None or not whole_scan(out_dir):
        return 0
    try:
        cfg = cli.load_config(root)
        h, g, ck = hunt.settings_of(cfg), generalhunt.settings_of(cfg), checklist.settings_of(cfg)
    except ValueError:
        return 0
    limit, per_files = int(h["more_passes"]), max(int(h["more_pass_files"]), 1)
    stop_after = int(h["more_stop_after"])
    doc = load(out_dir) or {}
    commit = hunt.commit_of(out_dir)
    done = [p for p in doc.get("passes") or [] if p.get("commit") == commit]
    on = {"general": generalhunt.on(g) and generalhunt.answered(out_dir), "checklist": checklist.on(ck) and checklist.answered(out_dir),
          "hunt": bool(h["on"]) and hunt.answered(out_dir, h)}
    kinds = [k for k in ORDER if on[k]]
    stopped, new = "", 0
    while kinds:
        t = todo(root, out_dir)
        if t is None:
            stopped = "not_counted"
            break
        if not t["files"]:
            stopped = "all_read"
            break
        if len(done) >= limit:
            stopped = "limit"
            break
        # each kind judged on its own passes: a dry general pass says nothing about the database hunt's next one
        dried = [k for k in kinds if dry([p for p in done if p.get("kind") == k], stop_after)]
        turn = [k for k in kinds if (k != "hunt" or t["sites"]) and k not in dried]
        kind = turn[len(done) % len(turn)] if turn else kinds[0]
        files = (t["sites"] if kind == "hunt" else t["files"])[:per_files]
        step = STEP[kind]
        est = _middle(run, step)
        room = budget.room_now(run, step)
        if room is not None and room < max(est, float(run.settings.get("min_call_usd") or 0.0)):
            stopped = "budget"      # money first: out of money is what to fix even when the passes also went dry
            log(f"reading: no more passes: est. ${max(room, 0):,.2f} left, under one pass (est. ${est:,.2f}); "
                f"{len(t['files'])} of {t['total']} server files unread")
            break
        if not turn:
            stopped = "no_payoff" if dried else "no_progress"
            if dried:
                log(f"reading: stopped: the last {stop_after} pass(es) of each kind ({', '.join(dried)}) found no new lead "
                    f"rated worth doing ([hunt] more_stop_after); {len(t['files'])} of {t['total']} server files unread")
            break
        log(f"reading: pass {len(done) + 1} ({kind}) over {len(files)} of the {len(t['files'])} unread server files")
        runner = generalcli._runner(agent, step, run)
        before, had = run.spent, _leads(out_dir)
        try:
            if kind == "general":
                cap = min(float(g["general_budget_usd"]) or est * 2, room if room is not None else 10**9)
                got = generalhunt.ask(root, out_dir, runner, {**g, "general_budget_usd": round(cap, 2)}, log=log, files=files)
            elif kind == "checklist":
                cap = min(float(ck["checklist_budget_usd"]) or est * 2, room if room is not None else 10**9)
                got = checklist.ask(root, out_dir, runner, {**ck, "checklist_budget_usd": round(cap, 2)}, log=log, files=files)
            else:
                cap = min(float(h["budget_usd"]) or est * 2, room if room is not None else 10**9)
                n0 = len((hunt.load(out_dir) or {}).get("leads") or [])
                got = hunt.ask(root, out_dir, runner, {**h, "budget_usd": round(cap, 2)}, log=log, rest=1, files=files)
                generalhunt.attach(out_dir)     # the database pass rewrote hunt.json: the general leads again
                got = {"more": [{"leads": max(len(got.get("leads") or []) - n0, 0)}]}
        except Exception as e:      # noqa: BLE001 -- a budget stop or a failed call: the scan goes on
            log(f"reading: pass {len(done) + 1} stopped ({type(e).__name__}: {e})")
            stopped = "budget" if run.stopped_by_budget else "failed"
            break
        after = todo(root, out_dir) or t
        found = int(((got or {}).get("more") or [{}])[-1].get("leads") or 0)
        new += found
        done.append({"commit": commit, "kind": kind, "listed": len(files), "read": len(t["files"]) - len(after["files"]),
                     "leads": found, "worth": worth(out_dir, had, h, g), "cost_usd": round(run.spent - before, 4)})
        _save(out_dir, doc, done, "", limit)
        if len(t["files"]) == len(after["files"]):
            stopped = "no_progress"     # a pass that opened none of its list: another of the same would not either
            break
    if kinds:
        _save(out_dir, doc, done, stopped, limit)
    return new


def _save(out_dir: Path, doc: dict, done: list, stopped: str, limit: int) -> None:
    doc.update(schema_version=1, passes=done, stopped=stopped, limit=limit)
    (Path(out_dir) / FILE).write_text(json.dumps(doc, indent=1))


def why_unread(out_dir: Path) -> str | None:
    """Why server files stay unread after the reading passes, as a coverage reason code: `pass_limit`, `budget`,
    `no_payoff` (each kind's last passes found no new lead rated worth doing), `not_reached` (a pass stopped or opened none of its list),
    or None (none of these passes ran or stopped)."""
    doc = load(out_dir) or {}
    return {"limit": "pass_limit", "budget": "budget", "no_progress": "not_reached", "no_payoff": "no_payoff",
            "failed": "not_reached"}.get(str(doc.get("stopped") or ""))
