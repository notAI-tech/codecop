"""The size plan: the cost of a scan sized to the repository up front, and a large repository covered busiest area first.

After discovery and the free first look (no model) the scan knows real counts. The plan is the repository's size class
and its steps, in order, each with what it covers, an estimated cost range and its state (done, partly, not started):

1. the measured wins reviewed (every engine): improvements whose same-output check passed, not called a fix until a
   review read the code behind them;
2. one step per area, busiest first. An area is a directory of entry points (a subdirectory with fewer than
   `[scan] area_min_entry_points` folds into its parent) with the statements, loops and files they reach; a statement
   reached from several areas belongs to the busiest. Busiest: the sum of its entry points' heat (heat.py: a user figure,
   the measured workload, imported counts, the agent, else the rules: the kind of entry point). A step means the area is
   finished: its questions asked (the fixes of its measured problems first), its handlers read by the database hunt, its
   leads proved or reviewed, its measured problems reviewed;
3. the rest of the repository, one figure.

Costs come from the plan's own estimates: each question at the estimator's range (the repository's ledger, then the
priors), a hunt pass at passprice's rate per file over the area's reading plan, a review at the review step's range, the
proofs at the prover's. They are estimates, said so wherever they are shown.

Small or large (`[scan] whole_repo_usd`): when the whole plan's upper estimate fits under it, the scan runs the whole
repository as before. Otherwise the repository is large: the budget is spent in step order, depth first (the wins, then
area 1 whole, then area 2, ...) and nothing is asked in an area the budget will not finish. What the budget covers is
printed before any money is spent. `codecop scan --area N` runs one step (a top-up of that area: stored answers reused).

Files: `<out>/size_plan.json` (the plan, carried in coverage.repository.checked.plan and so the bundle, the API, MCP and
the console) and, in a scan limited to areas, `<engine out>/area_scope.json` (what the reading plan, the queue and the
review keep). No network, no agent here.
"""

from __future__ import annotations

import json
import math
import os
from collections import Counter
from pathlib import Path

FILE = "size_plan.json"
SCOPE_FILE = "area_scope.json"
SCHEMA_VERSION = 1
QUESTION_KINDS_SHARED = ("table_profile", "areas")         # asked once for the whole scan: counted with the first step
READING_KINDS = ("hunt", "hunt_general", "hunt_checklist", "prove", "prove_general")


def settings_of(config: dict | None) -> dict:
    from .multi import scan_settings
    s = scan_settings((config or {}).get("scan"))
    return {"whole_repo_usd": max(float(s["whole_repo_usd"]), 0.0), "area_min_entry_points": max(int(s["area_min_entry_points"]), 1),
            "plan_areas_listed": max(int(s["plan_areas_listed"]), 1), "assembled_share": min(max(float(s["assembled_share"]), 0.0), 1.0)}


def assembled_share(ledger: dict | None, config: dict | None) -> float:
    """The share of ranked statements the assemble step writes out from their builders: this repository's ledger
    (assemble items per rank item, once both ran) or `[scan] assembled_share`."""
    ranked = assembled = 0
    for r in (ledger or {}).get("runs") or []:
        for c in r.get("calls") or []:
            if c.get("status") == "done" and c.get("step") == "rank":
                ranked += int(c.get("items") or 0)
            elif c.get("status") == "done" and c.get("step") == "assemble":
                assembled += int(c.get("items") or 0)
    if ranked and assembled:
        return min(assembled / ranked, 1.0)
    return settings_of(config)["assembled_share"]


def _load(path: Path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def _key(o: dict) -> tuple:
    return (o.get("kind"), o.get("name"), o.get("file"), o.get("line"))


# ---- areas -----------------------------------------------------------------------------------------------------------

_AREAS: dict[tuple, list[dict]] = {}


def areas_of(inventory: dict, root: Path | None = None, config: dict | None = None, out_dir: Path | None = None) -> list[dict]:
    """The repository's areas, busiest first: [{n, path, entry_points, keys, sites, files, plan_files, heat}]. An area is
    a module of entry points (module_of: a file with the directory of the same name) with its submodules of fewer than
    `[scan] area_min_entry_points` folded in, deepest first. Cached per inventory and settings."""
    st = settings_of(config)
    cs = inventory.get("call_sites") or []
    stamp = (str(inventory.get("generated_at") or id(inventory)), len(cs), str((cs[-1] if cs else {}).get("id") or ""),
             len(inventory.get("entry_points") or []), st["area_min_entry_points"], str(out_dir or ""))
    if stamp in _AREAS:
        return _AREAS[stamp]
    from .discover.base import is_test_path
    eps = [e for e in inventory.get("entry_points") or [] if e.get("kind") != "test" and e.get("file") and not is_test_path(str(e["file"]))]
    group: dict[str, list[dict]] = {}
    for e in eps:
        group.setdefault(module_of(str(e["file"])), []).append(e)
    least = st["area_min_entry_points"]
    changed = True
    while changed:      # a directory with few entry points folds into its parent, deepest first
        changed = False
        for d in sorted(group, key=lambda x: (-x.count("/"), x)):
            if d and d in group and len(group[d]) < least:
                group.setdefault(os.path.dirname(d), []).extend(group.pop(d))
                changed = True
    heat_of = _entry_heat(eps, inventory, root, config, out_dir)
    areas = []
    for d, members in group.items():
        areas.append({"path": d or ".", "keys": [_key(e) for e in members], "entry_points": len(members),
                      "by_kind": dict(Counter(str(e.get("kind") or "other") for e in members)),
                      "heat": round(sum(heat_of.get(_key(e), 0.0) for e in members), 2), "files_entry": sorted({str(e["file"]) for e in members})})
    areas.sort(key=lambda a: (-a["heat"], -a["entry_points"], a["path"]))
    area_of_key = {k: i for i, a in enumerate(areas) for k in a["keys"]}
    sites: list[list[str]] = [[] for _ in areas]
    files: list[set] = [set(a["files_entry"]) for a in areas]
    for s in inventory.get("call_sites") or []:
        if s.get("is_test") or s.get("role") == "test" or not s.get("id"):
            continue
        hit = [area_of_key[_key(o)] for o in s.get("origins") or [] if _key(o) in area_of_key]
        if hit:
            i = min(hit)        # the busiest area that reaches it
            sites[i].append(s["id"])
            files[i].add(str(s.get("file") or ""))
    from . import huntplan
    ranked = huntplan.entries(inventory)
    for i, a in enumerate(areas):
        a["n"] = i + 1
        a["sites"] = sites[i]
        a["statements"] = len(sites[i])
        a["files"] = sorted(f for f in files[i] if f)
        a["plan_files"] = len(huntplan.plan(inventory, set(a["keys"]), ranked))
    _AREAS.clear()
    _AREAS[stamp] = areas
    return areas


MODULE_FILES = ("mod", "index", "__init__", "lib", "main")


def module_of(path: str) -> str:
    """The module a file is: its path without the extension (`a/b/c.rs` and the directory `a/b/c/` are one module), a
    directory's own module file (mod.rs, index.ts, __init__.py, lib.rs, main.go) its directory."""
    stem = os.path.splitext(path)[0]
    d, base = os.path.split(stem)
    return d if base in MODULE_FILES else stem


def _entry_heat(eps: list[dict], inventory: dict, root: Path | None, config: dict | None, out_dir: Path | None) -> dict:
    """entry key -> calls a day as heat.py rates it (10 ** its heat_log): a user figure, the measured workload, imported
    counts, the agent, else the kind of entry point. Never raises: no heat, every entry point weighs the same."""
    try:
        from . import heat
        fx = heat.load(out_dir, root=root, config=config, inventory=inventory)
        out = {}
        for i, e in enumerate(eps):
            sid = f"entry:{i}"
            fx.sites[sid] = {"id": sid, "file": e.get("file"), "line": e.get("line"), "role": "app", "symbol": e.get("symbol") or "",
                             "origins": [{**e, "hops": 0}]}
            h = heat.compute({"id": sid, "kind": "entry", "site": {"file": e.get("file"), "line": e.get("line")}}, fx)
            out[_key(e)] = 10 ** float(h.get("heat_log") or 0.0)
        return out
    except Exception:       # noqa: BLE001 -- ranking by heat is a help, never a failed plan
        return {_key(e): 1.0 for e in eps}


def find(areas: list[dict], spec: str) -> dict | None:
    """An area by its number (1 = busiest) or its path (whole, or a unique ending)."""
    spec = str(spec or "").strip().strip("/")
    if spec.isdigit():
        n = int(spec)
        return next((a for a in areas if a["n"] == n), None)
    exact = [a for a in areas if a["path"] == spec]
    if exact:
        return exact[0]
    ends = [a for a in areas if a["path"].endswith("/" + spec) or a["path"].endswith(spec)]
    return ends[0] if len(ends) == 1 else None


# ---- what belongs where ----------------------------------------------------------------------------------------------

def _places(inventory: dict, areas: list[dict]) -> tuple[dict, dict, dict]:
    """(site id -> area n, (file, line) -> area n, file -> area n of most of its sites)."""
    by_site = {sid: a["n"] for a in areas for sid in a["sites"]}
    by_place, per_file = {}, {}
    for s in inventory.get("call_sites") or []:
        n = by_site.get(s.get("id"))
        if n is None:
            continue
        by_place[(str(s.get("file") or ""), int(s.get("line") or 0))] = n
        per_file.setdefault(str(s.get("file") or ""), Counter())[n] += 1
    return by_site, by_place, {f: c.most_common(1)[0][0] for f, c in per_file.items()}


def item_area(it: dict, places: tuple) -> object:
    """A queue item's step: an area number, "shared" (asked once for the scan), "reading" (the hunts and the proofs of
    their leads: kept to the areas by the reading plan) or "rest"."""
    kind = it.get("kind")
    if kind in READING_KINDS:
        return "reading"
    if kind in QUESTION_KINDS_SHARED:
        return "shared"
    if it.get("area") is not None:      # an item that knows its area (the finders' questions, findcli.queue_items)
        return it["area"]
    by_site, by_place, by_file = places
    ref = str(it.get("ref") or "")
    if ref in by_site:
        return by_site[ref]
    f, line = str(it.get("file") or ""), int(it.get("line") or 0)
    if (f, line) in by_place:
        return by_place[(f, line)]
    return by_file.get(f, "rest") if f else "rest"


def label_sites(out_dir: Path) -> dict[str, list[str]]:
    """finding label (B-, W-, Q-) -> its call site ids, from the stage files of one engine's out dir."""
    out: dict[str, list[str]] = {}
    for s in (_load(Path(out_dir) / "baseline.json") or {}).get("statements") or []:
        if isinstance(s, dict) and s.get("finding"):
            out.setdefault(str(s["finding"]), []).extend(str(x) for x in s.get("site_ids") or [])
    for name in ("writes.json", "rank.json"):
        for c in (_load(Path(out_dir) / name) or {}).get("candidates") or []:
            if isinstance(c, dict) and c.get("finding") and c.get("id"):
                out.setdefault(str(c["finding"]), []).append(str(c["id"]))
    for f in (_load(Path(out_dir) / "findings.json") or {}).get("findings") or []:
        if isinstance(f, dict) and f.get("finding") and f.get("id"):
            out.setdefault(str(f["finding"]), []).append(str(f["id"]))
    return out


def measured(out_dir: Path, places: tuple, shared_kinds: bool = True) -> dict:
    """{"wins": {area or "rest": n}, "problems": {...}}: what the first look measured in one engine's out dir, by step."""
    from .scanplan import is_win
    sites = label_sites(out_dir)
    by_site, by_place, by_file = places
    wins, problems = Counter(), Counter()

    def where(label: str, f: str = "", line: int = 0):
        for sid in sites.get(label) or []:
            if sid in by_site:
                return by_site[sid]
        return by_place.get((f, line)) or by_file.get(f) or "rest"
    outcomes = ((_load(Path(out_dir) / "bench.json") or {}).get("outcomes") or {})
    for label, o in outcomes.items() if isinstance(outcomes, dict) else []:
        if is_win(o):
            wins[where(label)] += 1
        elif isinstance(o, dict) and o.get("state") == "blocked":
            problems[where(label)] += 1
    try:
        from . import sharedkinds
        from .kinds import all_kinds, pipeline
        # an engine that is not the owner of the engine-independent kinds does not count them (they run once, in the owner)
        taken = {k.name for k in all_kinds() if not sharedkinds._per_engine(k.name)} if not shared_kinds else set()
        for k in all_kinds():
            if k.name in taken:
                continue
            for f in (pipeline.load(out_dir, k.name) or {}).get("findings") or []:
                o = f.get("outcome") if isinstance(f, dict) else None
                s = f.get("site") if isinstance(f, dict) and isinstance(f.get("site"), dict) else {}
                at = by_place.get((str(s.get("file") or ""), int(s.get("line") or 0))) or by_file.get(str(s.get("file") or "")) or "rest"
                if is_win(o):
                    wins[at] += 1
                elif isinstance(o, dict) and o.get("state") == "blocked":
                    problems[at] += 1
    except Exception:       # noqa: BLE001 -- the kinds' files are optional here
        pass
    return {"wins": dict(wins), "problems": dict(problems)}


# ---- one engine's part -----------------------------------------------------------------------------------------------

def _rng(a, b=(0.0, 0.0)) -> list[float]:
    return [round(float(a[0]) + float(b[0]), 2), round(float(a[1]) + float(b[1]), 2)]


def _pass_steps(config: dict | None) -> list[str]:
    from . import checklist, generalhunt, hunt
    steps = []
    try:
        if hunt.settings_of(config)["on"]:
            steps.append("hunt")
        if generalhunt.on(generalhunt.settings_of(config)):
            steps.append("hunt_general")
        if checklist.on(checklist.settings_of(config)):
            steps.append("hunt_checklist")
    except ValueError:
        steps = ["hunt"]
    from . import scanparts     # `--parts`: only the passes of the parts asked
    return [st for st in steps if scanparts.pass_on("hunt" if st == "hunt" else "general")]


def hunt_cost(plan_files: int, ledger: dict | None, agent: dict, step: str = "hunt") -> tuple[float, float, int]:
    """(low, high, passes) of the passes of `step` that read `plan_files` reading-plan files: each pass reads up to
    pass_max_files - pass_base_files plan files, at passprice's rate per file of size (never under one call)."""
    if plan_files <= 0:
        return 0.0, 0.0, 0
    from . import passprice
    base, most = float(agent.get("pass_base_files") or 0), float(agent.get("pass_max_files") or 1)
    n = max(math.ceil(plan_files / max(most - base, 1.0)), 1)
    size = min(base + plan_files / n, most)
    floor = float(agent.get("min_call_usd") or 0.0)
    r_lo, r_hi, _ = passprice.rates(step, ledger, agent, "repo")
    return round(n * max(r_lo * size, floor), 2), round(n * max(r_hi * size, r_lo * size, floor), 2), n


def lead_cost(est, config: dict | None) -> tuple[float, float]:
    """The leads one area's database hunt may raise, as the plan counts them before any hunt answers (`[hunt]
    prove_plan_leads`): each proved (a replica measured in the sandbox) and read twice by the likely tier. A step's
    estimate holds its three stages: read the area, prove what it raised and ask its questions, review what was measured."""
    from . import hunt
    try:
        st = hunt.settings_of(config)
    except ValueError:
        return 0.0, 0.0
    if not st.get("on"):
        return 0.0, 0.0
    n = min(int(st["prove_plan_leads"]), int(st["max_prove_leads"]))
    a, b = est.range("review", 2 * n)
    c, d = est.range("prove", n) if st.get("prove") else (0.0, 0.0)
    return round(a + c, 2), round(b + d, 2)


def engine_part(out_dir: Path, items: list[dict], est, inventory: dict, areas: list[dict], config: dict | None,
                owner: bool = True, shared_kinds: bool = True) -> dict:
    """One engine's costs by step, from its queue (items carrying est_low_usd/est_high_usd, as budget.plan sets them) and
    what its first look measured: {"areas": {n: {...}}, "wins": {...}, "shared": [lo, hi], "rest": {...}}. The hunts and
    proofs are counted in the engine that runs them (`owner`)."""
    places = _places(inventory, areas)
    m = measured(out_dir, places, shared_kinds)
    if (Path(out_dir) / "findings.json").exists():
        m["problems"] = dict(_open_problems(Path(out_dir), places))       # reviewed ones are done: only the rest costs
    per_review = est.range("review", 1)
    by: dict = {}

    def slot(key) -> dict:
        return by.setdefault(key, {"questions": 0, "by_kind": Counter(), "problems": 0, "wins": 0, "est": [0.0, 0.0],
                                   "asked": 0})
    shared = [0.0, 0.0]
    for it in items:
        where = item_area(it, places)
        if where == "reading":
            continue
        rng = (float(it.get("est_low_usd") or 0.0), float(it.get("est_high_usd") or 0.0))
        if where == "shared":
            shared = _rng(shared, rng)
            continue
        s = slot(where)
        s["questions"] += 1
        s["by_kind"][str(it.get("kind"))] += 1
        s["est"] = _rng(s["est"], rng)
        if it.get("kind") == "statement":
            s["ranked"] = s.get("ranked", 0) + 1
    # the statements the rank will find built at run time are written out from their builders in the same step (the
    # assemble pass): not in the queue before the rank answers, so priced here at the assemble step's price per item
    share = assembled_share(est.ledger, config)
    per_asm = est.range("assemble", 1)
    for s in by.values():
        n = math.ceil(share * s.pop("ranked", 0))
        if n:
            s["assembled_expected"] = n
            s["est"] = _rng(s["est"], (per_asm[0] * n, per_asm[1] * n))
    for where, n in m["problems"].items():
        s = slot(where)
        s["problems"] += n
        s["est"] = _rng(s["est"], (per_review[0] * n, per_review[1] * n))
    wins = sum(m["wins"].values())
    for where, n in m["wins"].items():
        slot(where)["wins"] += n
    if owner:
        agent = est.s
        steps = _pass_steps(config)
        lead = lead_cost(est, config)
        from . import ledger    # the plan files an earlier scan read, unchanged since, are not read again (ledger.py)
        left = ledger.unread_plan_files(out_dir, inventory, areas)
        if "hunt" in steps:
            for a in areas:
                lo, hi, passes = hunt_cost(int(left.get(a["n"], a.get("plan_files") or 0)), est.ledger, agent, "hunt")
                if not passes:
                    continue
                s = slot(a["n"])
                s["passes"] = passes
                s["est"] = _rng(s["est"], (lo + lead[0], hi + lead[1]))
        # the general and checklist passes read the scan's areas once (one pass each over their reading plan): with the
        # first step, like the table sizes
        first = max((int(left.get(a["n"], a.get("plan_files") or 0)) for a in areas[:1]), default=0)
        for step in steps:
            if step != "hunt" and first:
                lo, hi, _n = hunt_cost(min(first, int(max(float(agent.get("pass_max_files") or 1) - float(agent.get("pass_base_files") or 0), 1))),
                                       est.ledger, agent, step)
                shared = _rng(shared, (lo, hi))
    out = {"areas": {}, "rest": None, "shared": shared, "wins": {"n": wins, "est": [round(per_review[0] * wins, 2), round(per_review[1] * wins, 2)]}}
    for k, s in by.items():
        row = {**s, "by_kind": dict(s["by_kind"])}
        if k == "rest":
            out["rest"] = row
        else:
            out["areas"][str(k)] = row
    return out


# ---- the plan --------------------------------------------------------------------------------------------------------

def combine(parts: dict[str, dict], areas: list[dict], budget: float | None, config: dict | None) -> dict:
    """The plan from every engine's part: the steps in order with their cost ranges, the size class, and what `budget`
    covers (the wins, then whole areas in order while the middle of their estimate fits; never part of an area)."""
    st = settings_of(config)
    wins_n = sum(int((p.get("wins") or {}).get("n") or 0) for p in parts.values())
    wins_est = [0.0, 0.0]
    shared = [0.0, 0.0]
    for p in parts.values():
        wins_est = _rng(wins_est, (p.get("wins") or {}).get("est") or (0, 0))
        shared = _rng(shared, p.get("shared") or (0, 0))
    steps = [{"key": "wins", "n": 0, "label": "measured gains reviewed", "covers": {"wins": wins_n}, "est_low_usd": wins_est[0],
              "est_high_usd": wins_est[1], "engines": {e: dict((p.get("wins") or {})) for e, p in parts.items()}}]
    for a in areas:
        rows = [(e, (p.get("areas") or {}).get(str(a["n"]))) for e, p in parts.items()]
        rows = [(e, r) for e, r in rows if r]
        est = [0.0, 0.0]
        cov = {"entry_points": a["entry_points"], "statements": a["statements"], "files": len(a["files"]),
                  "plan_files": int(a.get("plan_files") or 0), "questions": 0, "problems": 0, "wins": 0, "hunt_passes": 0}
        for _e, r in rows:
            est = _rng(est, r["est"])
            cov["questions"] += int(r.get("questions") or 0)
            cov["problems"] += int(r.get("problems") or 0)
            cov["wins"] += int(r.get("wins") or 0)
            cov["hunt_passes"] = max(cov["hunt_passes"], int(r.get("passes") or 0))
        steps.append({"key": f"area-{a['n']}", "n": a["n"], "area": a["path"], "label": a["path"], "covers": cov,
                      "by_kind": a.get("by_kind") or {}, "heat": a["heat"], "est_low_usd": est[0], "est_high_usd": est[1],
                      "engines": {e: [round(r["est"][0], 2), round(r["est"][1], 2)] for e, r in rows}})
    rest = [0.0, 0.0]
    rq = rp = 0
    for p in parts.values():
        r = p.get("rest") or {}
        rest = _rng(rest, r.get("est") or (0, 0))
        rq += int(r.get("questions") or 0)
        rp += int(r.get("problems") or 0)
    if steps and len(steps) > 1:        # asked once for the scan (table sizes, code areas): with the first area
        steps[1]["est_low_usd"], steps[1]["est_high_usd"] = _rng((steps[1]["est_low_usd"], steps[1]["est_high_usd"]), shared)
    else:
        rest = _rng(rest, shared)
    tail = {"key": "rest", "n": None, "label": "the rest of the repository", "covers": {"questions": rq, "problems": rp},
            "est_low_usd": rest[0], "est_high_usd": rest[1]}
    lo = round(sum(s["est_low_usd"] for s in steps) + tail["est_low_usd"], 2)
    hi = round(sum(s["est_high_usd"] for s in steps) + tail["est_high_usd"], 2)
    large = hi > st["whole_repo_usd"] + 1e-9
    plan = {"schema_version": SCHEMA_VERSION, "size": "large" if large else "small", "whole_repo_usd": st["whole_repo_usd"],
            "est_low_usd": lo, "est_high_usd": hi, "cost_is_estimate": True, "areas": len(areas),
            "entry_points": sum(a["entry_points"] for a in areas), "statements": sum(a["statements"] for a in areas),
            "steps": steps, "rest": tail}
    plan["budget"] = covers(plan, budget)
    return plan


def mid(step: dict) -> float:
    return (float(step.get("est_low_usd") or 0.0) + float(step.get("est_high_usd") or 0.0)) / 2


def covers(plan: dict, budget: float | None, done: set | None = None, least: float = 0.5) -> dict:
    """What `budget` covers in step order: {usd, steps: [keys], areas: [n], partly: n or None, text}. A small repository:
    everything (the whole repository, as before). A large one, depth first: the wins, then whole areas in order while the
    middle of their estimate fits, then the next area in part with what is left (at least `least`, one call): never a
    question in an area after one the budget does not finish. Steps already done are not paid again."""
    done = done or set()
    steps = plan.get("steps") or []
    n_areas = sum(1 for s in steps if s["key"] != "wins")
    if plan.get("size") != "large":
        return {"usd": budget, "steps": [s["key"] for s in steps] + ["rest"], "areas": [s["n"] for s in steps if s["key"] != "wins"],
                "whole": True, "partly": None,
                "text": (f"{_usd(budget)}: the whole repository in value order, as before (est. {_usd(plan['est_low_usd'])}–"
                         f"{_usd(plan['est_high_usd'])} to cover all of it)") if budget is not None else "the whole repository"}
    left = float(budget) if budget is not None else math.inf
    keys, areas, partly = [], [], None
    for s in steps:
        if s["key"] in done:
            continue
        need = mid(s)
        if need > left + 1e-9:
            if s["key"] == "wins":
                continue        # wins the budget cannot all review: the reviews it can pay still come first (scanplan)
            if left >= least:
                partly = s["n"]
                keys.append(s["key"])
                areas.append(s["n"])
                left = 0.0
            break
        left -= need
        keys.append(s["key"])
        if s["key"] != "wins":
            areas.append(s["n"])
    return {"usd": budget, "steps": keys, "areas": areas, "whole": False, "partly": partly,
            "left_usd": None if budget is None else round(max(left, 0.0), 2),
            "text": covers_text(budget, keys, areas, n_areas, partly, steps,
                                done_areas=[s["n"] for s in steps if s["key"] in done and s["key"] != "wins"])}


def _area_list(ns: list) -> str:
    a, b = min(ns), max(ns)
    return f"area {a}" if a == b else f"areas {a}-{b}" if len(ns) == b - a + 1 else f"areas {', '.join(str(x) for x in ns)}"


def covers_text(budget, keys: list, areas: list, n_areas: int, partly=None, steps: list | None = None,
                done_areas: list | None = None) -> str:
    got = []
    if "wins" in keys:
        got.append("wins reviewed")
    whole = [a for a in areas if a != partly]
    if whole:
        a, b = min(whole), max(whole)
        got.append(f"area {a} of {n_areas}" if a == b else f"areas {a}-{b} of {n_areas}" if len(whole) == b - a + 1
                   else f"areas {', '.join(str(x) for x in whole)} of {n_areas}")
    if partly is not None:
        st = next((s for s in steps or [] if s.get("n") == partly and s["key"] != "wins"), None)
        got.append(f"part of area {partly} of {n_areas}" + (f" (est. ${st['est_low_usd']:,.2f}–{st['est_high_usd']:,.2f} to finish it)" if st else ""))
    what = ", ".join(got) if got else "no step (the first step's estimate is larger)"
    if done_areas:      # the areas earlier scans finished: not paid again, so the budget's areas start after them
        what += f" ({_area_list(sorted(done_areas))} of {n_areas} done)"
    return f"{_usd(budget)} covers: {what}" if budget is not None else what


def step_covers(plan: dict, budget, sc: dict | None) -> dict | None:
    """What a `--area N` (or `--area wins`) scan's budget covered: that one step, with its estimate. None for a scan
    that was not one step (its budget covers steps in order: `covers`)."""
    why = str((sc or {}).get("why") or "")
    if not why.startswith("--area"):
        return None
    steps = plan.get("steps") or []
    n_areas = sum(1 for s in steps if s["key"] != "wins")
    ns = [a.get("n") for a in (sc or {}).get("areas") or [] if isinstance(a, dict)]
    st = next((s for s in steps if s["key"] != "wins" and s.get("n") in ns), None) if ns else \
        next((s for s in steps if s["key"] == "wins"), None)
    what = (f"area {st['n']} of {n_areas}" if ns else "measured gains reviewed") if st else why.replace("--area", "area").strip()
    # the step's estimate is what is left of it now: said so once the step has started
    rng = f"${float((st or {}).get('est_low_usd') or 0):,.2f}–{float((st or {}).get('est_high_usd') or 0):,.2f}"
    est = "" if not st else ", done" if st.get("state") == "done" else \
        f" (est. {rng} to finish it)" if st.get("state") == "partly" else f" (est. {rng})"
    return {"usd": budget, "steps": [st["key"]] if st else [], "areas": ns, "partly": None, "whole": False, "step": why,
            "text": f"{_usd(budget)} for one step: {what}{est}"}


def _usd(v) -> str:
    return "no budget" if v is None else f"${float(v):,.2f}".replace(".00", "")


# ---- the plan of an out dir, and its state ---------------------------------------------------------------------------

def _engine_dirs(out_dir: Path) -> list[tuple[str, Path]]:
    from .coverage import out_layout
    top, index, runs = out_layout(Path(out_dir))
    if index is None:       # one engine: the out dir itself
        return [((runs[0].engine if runs else "") or "", Path(top).resolve())]
    got = [(r.engine, Path(top / r.directory).resolve()) for r in runs if getattr(r, "directory", None)]
    return got or [("", Path(out_dir).resolve())]


def _estimator(d: Path, config: dict | None):
    from . import budget, checklist, generalhunt, generalprove, hunt, prover, sceptic  # noqa: F401 -- their queue kinds' priors
    try:
        st = budget.agent_settings((config or {}).get("agent"), (config or {}).get("review"))
    except ValueError:
        st = budget.agent_settings(None)
    return budget.Estimator(st, budget.load_ledger(d), d)


def build(out_dir: Path, root: Path | None = None, config: dict | None = None, budget: float | None = None,
          rows: list[dict] | None = None) -> dict | None:
    """The plan of a scanned out dir (single engine or the top of a multi-engine scan), from each engine's agent_plan.json
    queue and its measurements, with each step's state. None without an inventory."""
    from .coverage import out_layout
    top, _i, _r = out_layout(Path(out_dir))
    inv = _load(top / "inventory.json")
    if not isinstance(inv, dict):
        return None
    if root is None:
        r = (inv.get("repo") or {}).get("root") or ""
        root = Path(r) if r and Path(r).is_dir() else None
    if config is None and root is not None:
        try:
            from .cli import load_config
            config = load_config(Path(root)) or {}
        except Exception:       # noqa: BLE001
            config = {}
    config = config or {}
    areas = areas_of(inv, root, config, top)
    dirs = _engine_dirs(out_dir)
    from .coverage_checked import hunts_dir
    owner_dir = hunts_dir(top).resolve()
    if owner_dir == top.resolve() and len(dirs) > 1:
        owner_dir = dirs[0][1]
    parts, plans = {}, {}
    asked = _asked(dirs)
    for engine, d in dirs:
        doc = _load(d / "agent_plan.json") or {}
        plans[engine] = doc
        # a scan limited to areas kept only theirs in its queue: the whole queue it priced (`size_queue`), less what the
        # agent answered since
        items = [it for it in (doc.get("size_queue") if isinstance(doc.get("size_queue"), list) else doc.get("queue")) or []
                 if isinstance(it, dict) and not (it.get("kind") in ("statement", "assembled") and str(it.get("ref")) in asked)]
        parts[engine or "repository"] = engine_part(d, items, _estimator(d, config), inv, areas, config, owner=d == owner_dir,
                                                    shared_kinds=d == owner_dir or len(dirs) == 1)
    if budget is None:
        budget = next((float(p["budget_usd"]) for p in plans.values() if isinstance(p.get("budget_usd"), (int, float))), None)
        split = _load(top / "budget_split.json") or {}
        if isinstance(split.get("budget_usd"), (int, float)):
            budget = float(split["budget_usd"])
    plan = combine(parts, areas, budget, config)
    plan["state_of"] = "plan"
    states(plan, top, inv, areas, dirs, owner_dir, rows)
    if plan.get("done"):
        plan["budget"] = covers(plan, budget, set(plan["done"]))
    step = step_covers(plan, budget, scope(dirs[0][1]) or scope(top))
    if step:        # `--area N`: the budget paid for that step, not for the steps in order
        plan["budget"] = {**(plan.get("budget") or {}), **step}
    plan["pull_requests"] = pull_requests(config, top)
    return plan


def states(plan: dict, top: Path, inv: dict, areas: list[dict], dirs: list, owner_dir: Path, rows: list[dict] | None = None) -> None:
    """Each step's state (done, partly, not_started) and, per area, the coverage figures: entry points whose statements
    were all, some or none judged, and read by a hunt. `rows`: coverage.repository's site rows when the caller has them."""
    from . import coverage_checked
    rows = _site_rows(top) if rows is None else rows
    reads = coverage_checked.hunt_reads(owner_dir, None)
    ran = {k: v for k, v in reads.items() if v["ran"]}
    read_any = set().union(*(v["files"] for v in ran.values())) if ran else None
    # an area is finished by this scan's (and this out dir's) passes; one an earlier scan finished, unchanged since, is
    # done through the ledger (ledger.py): carried reading alone does not finish its questions and reviews
    fresh = [v["files"] for k, v in ran.items() if k != "carried"]
    read_fresh = set().union(*fresh) if fresh else None
    from . import ledger
    was_done = ledger.done_steps(owner_dir, None, inv, areas)
    unreviewed = _unreviewed(dirs, _places(inv, areas))
    asked = _asked(dirs)
    eps = [e for e in inv.get("entry_points") or [] if e.get("kind") != "test"]
    for s in plan["steps"]:
        if s["key"] == "wins":
            left = _wins_unreviewed(dirs)
            n = int(s["covers"].get("wins") or 0)
            s["state"] = "done" if not left else "not_started" if left >= n else "partly"
            s["left"] = {"wins": left}
            continue
        a = next((x for x in areas if x["n"] == s["n"]), None)
        if a is None:
            continue
        keep = set(a["keys"])
        ep = coverage_checked._entry_points({"entry_points": [e for e in eps if _key(e) in keep], "call_sites": inv.get("call_sites") or []},
                                            rows, read_any, None, 0)
        fig = {"entry_points": ep["total"], "all": ep["db_all"], "some": ep["db_some"], "none": ep["db_none"],
               "no_statements": ep["db_no_statements"], "read": ep["read"], "checked": ep["checked"]}
        s["figures"] = fig
        sites = set(a["sites"])
        probs = unreviewed.get(s["n"], 0)
        q_asked = sum(1 for sid in asked if sid in sites)
        s["left"] = {"problem_reviews": probs, "entry_points_not_read": fig["entry_points"] - fig["read"]}
        started = fig["read"] > 0 or q_asked > 0
        read_now = fig["read"] if read_fresh == read_any else coverage_checked._entry_points(
            {"entry_points": [e for e in eps if _key(e) in keep], "call_sites": inv.get("call_sites") or []}, rows, read_fresh, None, 0)["read"]
        finished = (read_now >= fig["entry_points"] - fig["no_statements"] or not a.get("plan_files")) and not probs and read_fresh is not None
        s["state"] = "done" if (finished and started) or s["key"] in was_done else "partly" if started else "not_started"
    plan["done"] = [s["key"] for s in plan["steps"] if s.get("state") == "done" and (s["key"] != "wins" or s["covers"].get("wins"))]


def _wins_unreviewed(dirs: list) -> int:
    """Measured wins (headed for Fixed or a trade-off) no review has read yet, for any reason (a free pass: no agent)."""
    from . import sceptic, showgate
    n = 0
    for _e, d in dirs:
        for f in (_load(d / "findings.json") or {}).get("findings") or []:
            o = f.get("outcome") if isinstance(f, dict) and isinstance(f.get("outcome"), dict) else {}
            ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
            was = ev.get("was") if isinstance(ev.get("was"), dict) else {}
            if o.get("reason") == sceptic.NOT_REVIEWED and showgate.path_of({**f, "outcome": {**o, **was}}) in ("fix", "trade_off"):
                n += 1
    return n


def _site_rows(top: Path) -> list[dict]:
    """coverage.repository's site rows (judged or not, per call site) of the scan."""
    try:
        from .coverage import out_layout, repository
        from .families.coverage_hook import load as families
        top, _index, runs = out_layout(Path(top))
        inv = _load(top / "inventory.json") or {}
        return repository(inv, runs, inv.get("probes") if isinstance(inv.get("probes"), dict) else None, with_sites=True,
                          families=families(top)).get("site_rows") or []
    except Exception:       # noqa: BLE001
        return []


def _open_problems(d: Path, places: tuple) -> Counter:
    """step -> measured problems with no fix that no review read yet (any reason), in one engine's findings.json."""
    from . import sceptic, showgate
    out: Counter = Counter()
    for f in (_load(d / "findings.json") or {}).get("findings") or []:
        o = f.get("outcome") if isinstance(f, dict) and isinstance(f.get("outcome"), dict) else {}
        ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
        was = ev.get("was") if isinstance(ev.get("was"), dict) else {}
        if o.get("reason") == sceptic.NOT_REVIEWED and showgate.path_of({**f, "outcome": {**o, **was}}) == "problem":
            st = f.get("site") if isinstance(f.get("site"), dict) else {}
            n = places[0].get(str(f.get("id") or "")) or places[1].get((str(st.get("file") or ""), int(st.get("line") or 0))) \
                or places[2].get(str(st.get("file") or "")) or "rest"
            out[n] += 1
    return out


def _unreviewed(dirs: list, places: tuple) -> dict:
    """area n -> measured problems whose review the money did not reach (every engine)."""
    from . import sceptic, showgate
    out: Counter = Counter()
    for _e, d in dirs:
        for f in (_load(d / "findings.json") or {}).get("findings") or []:
            o = f.get("outcome") if isinstance(f, dict) and isinstance(f.get("outcome"), dict) else {}
            ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
            was = ev.get("was") if isinstance(ev.get("was"), dict) else {}
            if o.get("reason") == sceptic.NOT_REVIEWED and ev.get("why") in ("budget_reached", "budget", "area_not_started") \
                    and showgate.path_of({**f, "outcome": {**o, **was}}) == "problem":
                s = f.get("site") if isinstance(f.get("site"), dict) else {}
                n = places[0].get(str(f.get("id") or "")) or places[1].get((str(s.get("file") or ""), int(s.get("line") or 0)))
                if n is not None:
                    out[n] += 1
    return out


def _asked(dirs: list) -> set:
    """Call site ids the agent answered about (rank.json's candidates and set-asides), every engine."""
    out = set()
    for _e, d in dirs:
        rk = _load(d / "rank.json") or {}
        for c in (rk.get("candidates") or []) + (rk.get("rejected") or []):
            if isinstance(c, dict) and c.get("id"):
                out.add(str(c["id"]))
    return out


def pull_requests(config: dict | None, top: Path | None = None) -> dict:
    """The line for pull-request checks on a large repository: the estimated cost of one check (from this machine's finished
    pull-request passes, else the price prior, at most `[agent] pr_budget_usd`) and how to turn them on."""
    from . import budget as budget_mod, checklist, generalhunt, hunt, passprice
    try:
        agent = budget_mod.agent_settings((config or {}).get("agent"), (config or {}).get("review"))
    except ValueError:
        agent = budget_mod.agent_settings(None)
    steps = ["hunt"]
    try:
        if generalhunt.on(generalhunt.settings_of(config)):
            steps.append("hunt_general")
        if checklist.on(checklist.settings_of(config)):
            steps.append("hunt_checklist")
        _ = hunt.settings_of(config)
    except ValueError:
        pass
    rows = [r for r in passprice._rows() if r.get("scope") == "pr" and float(r.get("cost_usd") or 0) > 0]
    if len(rows) >= int(agent.get("pass_min_rows") or 1):
        costs = sorted(float(r["cost_usd"]) for r in rows)
        lo, hi = costs[len(costs) // 2] * len(steps), costs[min(int(len(costs) * 0.9), len(costs) - 1)] * len(steps)
        basis = f"from {len(rows)} finished pull-request passes on this machine"
    else:
        size = float(agent.get("pass_base_files") or 0)
        lo = sum(passprice.SEED_PR.get(s, passprice.SEED_PR["hunt"])[0] * size for s in steps)
        hi = sum(passprice.SEED_PR.get(s, passprice.SEED_PR["hunt"])[1] * size for s in steps)
        basis = "price prior (no finished check measured here)"
    cap = float(agent.get("pr_budget_usd") or 0) or None
    if cap is not None:
        lo, hi = min(lo, cap), min(hi, cap)
    return {"on": None, "est_low_usd": round(lo, 2), "est_high_usd": round(hi, 2), "basis": basis, "cap_usd": cap,
            "command": "codecop repos settings triggers.pull_request.enabled --set true",
            "local": "codecop scan --changed-since origin/main", "cost_is_estimate": True}


# ---- a scan limited to areas -----------------------------------------------------------------------------------------

def write_scope(out_dir: Path, areas: list[dict], chosen: list[int], why: str, wins: bool = True, after: bool = False) -> dict:
    """area_scope.json: the areas this scan covers (what the reading plan, the queue and the review keep), and whether
    the measured wins' reviews are one of its steps (`wins`; not in `--area N`). `after`: a whole scan whose budget
    ends inside the areas: the other areas' questions and problems come after the chosen areas', with what money is
    left (keep_items, order_problems); `--area N` asks nothing outside its area."""
    keep = [a for a in areas if a["n"] in set(chosen)]
    doc = {"schema_version": SCHEMA_VERSION, "why": why, "wins": bool(wins), "after": bool(after),
           "areas": [{"n": a["n"], "path": a["path"]} for a in keep],
           "keys": [list(k) for a in keep for k in a["keys"]], "site_area": {s: a["n"] for a in keep for s in a["sites"]},
           "files": sorted({f for a in keep for f in a["files"]})}
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    (Path(out_dir) / SCOPE_FILE).write_text(json.dumps(doc, indent=1))
    return doc


def clear_scope(out_dir: Path) -> None:
    try:
        (Path(out_dir) / SCOPE_FILE).unlink()
    except OSError:
        pass


def scope(out_dir: Path) -> dict | None:
    """The areas this scan covers, or None (the whole repository). An engine directory reads its own file."""
    doc = _load(Path(out_dir) / SCOPE_FILE)
    return doc if isinstance(doc, dict) and isinstance(doc.get("keys"), list) else None


def scope_keys(out_dir: Path) -> set | None:
    s = scope(out_dir)
    return None if s is None else {tuple(k) for k in s["keys"]}


def keep_items(items: list[dict], inventory: dict, areas: list[dict], chosen: list[int], reading: bool = True,
               shared: bool = True, lead_ok=None, after: bool = False) -> list[dict]:
    """The queue of a scan limited to areas: its questions in the chosen areas, each with `area_rank` (its area's place:
    budget.value_key asks area 1's before area 2's), the reading (kept to the areas by the reading plan; not with
    `reading` false: the wins only) and what is asked once for the scan; nothing of the areas it will not finish.
    `after` (a whole scan, not `--area N`): the other areas' questions too, ranked after every chosen area's (busiest
    area first, the rest of the repository last): the plan's estimate does not fit them, the money the chosen areas
    leave does (budget.top_up)."""
    places = _places(inventory, areas)
    rank = {n: i + 1 for i, n in enumerate(chosen)}
    later: dict = {}
    if after:       # the finders' questions (they know their area) keep to the chosen areas: finders/ask.py asks no other
        later = {a["n"]: len(chosen) + int(a["n"]) for a in areas if a["n"] not in rank}
        later["rest"] = len(chosen) + max((int(a["n"]) for a in areas), default=0) + 1
    out = []
    for it in items:
        w = item_area(it, places)
        if w == "reading" and not reading:
            continue
        if w == "shared" and not shared:
            continue        # `--area N`: table sizes and code areas are the first scan's, not this step's
        if w == "reading" and lead_ok is not None and it.get("kind") in ("prove", "prove_general") and not lead_ok(it.get("ref")):
            continue        # a proof of another area's lead is that area's step
        if w in ("reading", "shared"):
            out.append(it)
        elif w in rank:
            out.append({**it, "area_rank": rank[w]})
        elif w in later and it.get("area") is None:
            out.append({**it, "area_rank": later[w]})
    return out


def hunt_settings(out_dir: Path, st: dict, agent: dict) -> dict:
    """A scan limited to areas: the database hunt reads their whole reading plan, in as many passes as it needs (each
    reads up to pass_max_files - pass_base_files plan files), each pass with the cap one pass has."""
    if not st.get("on"):
        return st
    if scope(out_dir) is None:
        # a pull request: as many passes as the change's code places need (huntscope.py), bought pass by pass
        from . import huntscope
        hs = huntscope.load(Path(out_dir)) or {}
        if hs.get("mode") != "changed_since":
            return st
        files = int(hs.get("code_places") or 0)
    else:
        from . import huntplan
        files = len(huntplan.unread(Path(out_dir))["rows"])
    per = max(float(agent.get("pass_max_files") or 1) - float(agent.get("pass_base_files") or 0), 1.0)
    n = max(math.ceil(files / per), 1)
    have = max(int(st.get("passes") or 1), 1)
    if n <= have:
        return st
    return {**st, "passes": n, "budget_usd": round(float(st["budget_usd"]) * n / have, 2)}


LEAD_AT = ("act_at", "write_at", "read_at", "function_at", "entry_point")


def lead_in_scope(out_dir: Path):
    """lead -> whether it belongs to this step: always in a whole scan; in a scan limited to areas, a lead whose own lines
    (else its entry point) are in one of the areas' files. Another area's lead is that area's step."""
    s = scope(out_dir)
    if s is None:
        return lambda ld: True
    files = set(s.get("files") or [])

    def ok(ld: dict) -> bool:
        at = [ld[k] for k in LEAD_AT if isinstance(ld, dict) and ld.get(k)]
        return any(str(a).rpartition(":")[0] in files for a in at)
    return ok


def keep_leads(out_dir: Path, leads: list[dict], left: dict) -> tuple[list[dict], dict]:
    """A pick of leads (the provers', the likely tier's) less those of another area's step, said in `left`."""
    ok = lead_in_scope(out_dir)
    mine = [ld for ld in leads if ok(ld)]
    for ld in leads:
        if not ok(ld):
            left[ld.get("id")] = "another area's step (sizeplan)"
    return mine, left


def wins_in_scope(out_dir: Path) -> bool:
    """Whether this scan's steps hold the measured wins' reviews: a whole scan, a large scan, `--area wins`; not an
    `--area N` (its wins were the first step's)."""
    s = scope(out_dir)
    return True if s is None else s.get("wins", True) is not False


def problem_in_scope(out_dir: Path):
    """label -> whether a measured problem's statement is in the areas this scan covers (always True for a whole scan):
    what the review reserve counts."""
    s = scope(out_dir)
    if s is None:
        return lambda label: True
    site_area = s.get("site_area") or {}
    sites = label_sites(Path(out_dir))
    return lambda label: any(x in site_area for x in sites.get(str(label)) or [])


def order_problems(findings: list[dict], out_dir: Path) -> tuple[list[dict], list[dict]]:
    """A scan limited to areas: (the measured problems of its areas, busiest area first; the others, not asked). A whole
    scan whose scope says `after`: the others follow its own, none left out (write_scope)."""
    s = scope(out_dir)
    if s is None:
        return findings, []
    rank = {a["n"]: i for i, a in enumerate(s.get("areas") or [])}
    site_area = s.get("site_area") or {}
    inv = _load(Path(out_dir) / "inventory.json") or {}
    by_place = {(str(x.get("file") or ""), int(x.get("line") or 0)): site_area[x["id"]] for x in inv.get("call_sites") or []
                if x.get("id") in site_area}
    mine, other = [], []
    for f in findings:
        st = f.get("site") if isinstance(f.get("site"), dict) else {}
        n = site_area.get(str(f.get("id") or "")) or by_place.get((str(st.get("file") or ""), int(st.get("line") or 0)))
        (mine if n in rank else other).append((rank.get(n, 0), f))
    mine = [f for _r, f in sorted(mine, key=lambda x: x[0])]
    if s.get("after"):      # a whole scan: the other areas' problems after its own, while the money lasts (sceptic.ask later)
        return mine + [f for _r, f in other], []
    return mine, [f for _r, f in other]


# ---- words -----------------------------------------------------------------------------------------------------------

STATE_WORDS = {"done": "done", "partly": "partly", "not_started": "not started"}


def _covers_words(s: dict) -> str:
    c = s.get("covers") or {}
    if s["key"] == "wins":
        # measured gains whose same-output check passed (trade-offs among them): not wins until the review says Fixed
        return f"{int(c.get('wins') or 0):,} measured gain(s) to review, every engine"
    if s["key"] == "rest":
        return f"{int(c.get('questions') or 0):,} questions · {int(c.get('problems') or 0):,} measured problems"
    bits = [f"{c.get('entry_points', 0):,} entry points", f"{c.get('statements', 0):,} statements",
            f"{c.get('questions', 0):,} questions", f"{c.get('problems', 0):,} problems", f"{c.get('plan_files', 0):,} handler files"]
    return " · ".join(bits)


def lines(plan: dict | None, path: str = "", listed: int | None = None) -> list[str]:
    """The plan as the terminal shows it."""
    if not plan or not plan.get("steps"):
        return []
    listed = listed or 20
    big = plan.get("size") == "large"
    out = [f"  size plan: {'large' if big else 'small'} repository · {plan.get('entry_points', 0):,} entry points in {plan.get('areas', 0):,} "
           f"areas · whole repository est. ${plan['est_low_usd']:,.2f}–{plan['est_high_usd']:,.2f} "
           + (f"(above [scan] whole_repo_usd ${plan['whole_repo_usd']:,.0f}: busiest area first)" if big
              else f"(within [scan] whole_repo_usd ${plan['whole_repo_usd']:,.0f}: the whole repository, as before)")]
    if big:
        pr = plan.get("pull_requests") or {}
        if pr:
            on = {True: "on", False: "off"}.get(pr.get("on"), "see the console")
            out.append(f"  pull-request checks: {on} · est. ${pr['est_low_usd']:,.2f}–{pr['est_high_usd']:,.2f} per check ({pr['basis']})"
                       f" · turn on: {pr['command']}")
    b = plan.get("budget") or {}
    if b.get("text"):
        out.append(f"  {b['text']}" + (f" · ${b['left_usd']:,.2f} of it fits no further whole step" if big and b.get("left_usd") and b.get("steps") else ""))
    if not big:
        return out
    chosen = set(b.get("steps") or [])
    rows = plan["steps"][:listed + 1]
    for s in rows:
        # no step number beside the area's: "area N" is what `--area N` and the covers line name
        name = "wins" if s["key"] == "wins" else f"area {s['n']}: {s['label']}"
        state = STATE_WORDS.get(s.get("state") or "", "")
        fig = s.get("figures")
        figs = (f" · judged all {fig['all']:,} / some {fig['some']:,} / none {fig['none']:,}, read {fig['read']:,} of {fig['entry_points']:,}"
                if fig else "")
        out.append(f"   {'*' if s['key'] in chosen else ' '}  {name[:72]:<72}  est. ${s['est_low_usd']:,.2f}–{s['est_high_usd']:,.2f}"
                   + (f"  {state}" if state else ""))
        out.append(f"         {_covers_words(s)}{figs}")
    more = plan["steps"][listed + 1:]
    if more:
        lo, hi = sum(s["est_low_usd"] for s in more), sum(s["est_high_usd"] for s in more)
        out.append(f"         +{len(more)} more areas est. ${lo:,.2f}–{hi:,.2f}")
    r = plan.get("rest") or {}
    out.append(f"         the rest of the repository: {_covers_words(r)} · est. ${r.get('est_low_usd', 0):,.2f}–{r.get('est_high_usd', 0):,.2f}")
    nxt = next((s for s in plan["steps"] if s.get("state") != "done"), None)
    if nxt is not None:
        arg = "wins" if nxt["key"] == "wins" else str(nxt["n"])
        out.append(f"  next step: codecop scan {path + ' ' if path else ''}--area {arg} --budget {max(math.ceil(nxt['est_high_usd']), 1)}"
                   "   (* = what the budget covers; costs are estimates; stored answers reused, nothing paid twice)")
    return out


def coverage_lines(plan: dict | None) -> list[str]:
    """`codecop coverage` on a large repository: the areas covered, busiest first, and per area the same figures."""
    if not plan or plan.get("size") != "large":
        return []
    areas = [s for s in plan.get("steps") or [] if s.get("key") != "wins"]
    n_all = int(plan.get("areas") or len(areas))
    done = sum(1 for s in areas if s.get("state") == "done")
    part = sum(1 for s in areas if s.get("state") == "partly")
    out = [f"Areas  {done:,} of {n_all:,} areas done, busiest first" + (f" · {part:,} partly" if part else "")
           + f" · whole repository est. ${plan['est_low_usd']:,.2f}–{plan['est_high_usd']:,.2f}"]
    for s in areas:
        if s.get("state") == "not_started" and s is not areas[0]:
            continue
        f = s.get("figures") or {}
        out.append(f"  area {s['n']} {str(s.get('label') or '')[:60]}: {STATE_WORDS.get(s.get('state') or '', '')}"
                   + (f" · all {f.get('all', 0):,} / some {f.get('some', 0):,} / none {f.get('none', 0):,} judged · read by a hunt "
                      f"{f.get('read', 0):,} of {f.get('entry_points', 0):,}" if f else ""))
    rest = n_all - sum(1 for s in areas if s.get("state") != "not_started" or s is areas[0])
    if rest > 0:
        out.append(f"  {rest:,} more areas not started (not looked at yet: neither a problem nor nothing to fix)")
    nxt = plan.get("next") or {}
    if nxt.get("command"):
        out.append(f"  next step: {nxt['command']}   (est. ${nxt['est_low_usd']:,.2f}–{nxt['est_high_usd']:,.2f})")
    return out


def write(out_dir: Path, plan: dict | None) -> None:
    if not plan:
        return
    try:
        (Path(out_dir) / FILE).write_text(json.dumps(plan, indent=1))
    except OSError:
        pass


def for_bundle(plan: dict | None, listed: int = 20) -> dict | None:
    """The plan as coverage.repository.checked.plan carries it: the steps listed (the rest summed), no site ids."""
    if not plan:
        return None
    steps = plan["steps"][:listed + 1]
    more = plan["steps"][listed + 1:]
    keep = ("key", "n", "label", "area", "covers", "est_low_usd", "est_high_usd", "state", "figures", "left", "heat")
    out = {k: plan.get(k) for k in ("schema_version", "size", "whole_repo_usd", "est_low_usd", "est_high_usd", "cost_is_estimate",
                                    "areas", "entry_points", "statements", "budget", "rest", "pull_requests", "done")}
    out["steps"] = [{k: s.get(k) for k in keep if k in s} for s in steps]
    if more:
        out["more"] = {"steps": len(more), "est_low_usd": round(sum(s["est_low_usd"] for s in more), 2),
                       "est_high_usd": round(sum(s["est_high_usd"] for s in more), 2)}
    nxt = next((s for s in plan["steps"] if s.get("state") != "done"), None)
    if nxt is not None:
        out["next"] = {"key": nxt["key"], "arg": "wins" if nxt["key"] == "wins" else str(nxt["n"]),
                       "est_low_usd": nxt["est_low_usd"], "est_high_usd": nxt["est_high_usd"],
                       "command": f"codecop scan --area {'wins' if nxt['key'] == 'wins' else nxt['n']} --budget {max(math.ceil(nxt['est_high_usd']), 1)}"}
    return out
