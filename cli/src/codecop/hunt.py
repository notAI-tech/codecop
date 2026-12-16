"""The hunt: one read-only agent pass over a repository's entry points that proposes leads (a scenario, file:line, tables,
the trigger, a proof sketch). A lead is never a finding. A lead an existing verifier can measure enters that kind as a
candidate (tagged `hunt`, run in slots of its own on top of the kind's schedule limit), after the rule's
own safety checks; the verifier and the review then decide as for any candidate. Every other lead stays "proposed, not
measured" (not_judged, transaction.claimed) in `<out>/hunt.json`. A cited file:line must exist (heat.cited).

Settings (`[hunt]` in codecop.toml): on, tier, budget_usd, max_leads, tool_calls, site_window. The call goes through
the run's budget and ledger (queue kind `hunt`); a scan that asks nothing (`--no-agent`) never hunts.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from . import budget

FILE = "hunt.json"
PROMPT_VERSION = "hunt-2"
SETTINGS = {
    "on": True,             # every paid scan reads the code for leads once (a free pass never does)
    "tier": "opus",         # the model tier of the hunt (best, balanced, fast, or opus, sonnet, haiku, or a model id)
    "passes": 1,            # reads of the code; their leads merged, one lead per site (a cheaper tier may read twice)
    "budget_usd": 3.5,      # what the hunt may spend in all its passes (est. at API rates), within the run budget
    "min_usd": 0.6,         # outside the plan's estimate: a smaller pass with what is free, down to this; below, none
    "max_leads": 12,        # leads asked for, best first
    "tool_calls": 60,       # the reading budget the prompt states
    "site_window": 6,       # a cited line matches an inventory statement this many lines away (multi-line calls)
    # the reading plan (huntplan.py): every entry point's code once before any area twice; the rows a prompt lists (0: none)
    "plan_files": 200,
    # after the planned steps, while the budget lasts, more reading passes over the server files no pass opened (readmore.py):
    # at most this many passes in a scan (0: none), each listing at most more_pass_files files
    "more_passes": 12,
    "more_pass_files": 24,
    # they stop paying off: a kind of pass stops after this many of its own passes in a row added no new lead rated worth
    # doing (the rating prove_matters takes); all stop when every kind has (0: off, read while the budget lasts)
    "more_stop_after": 2,
    # schedules the leads' candidates may start on top of the kind's own max_scenarios, their time on top of its
    # max_seconds: a lead never takes a rule candidate's turn
    "max_lead_scenarios": 20,
    # a later scan reuses the stored hunt while no file it opened or cited changed and no file with statements or entry
    # points was added, and a stored proof while nothing it depends on changed (proofdeps.py); false: asked again
    "reuse": True,
    # a pull request (`codecop scan --changed-since`) hunts the change and the code one call away (huntscope.py); true:
    # the whole repository, as a full scan does
    "pr_whole_repo": False,
    # a pull request proves only the leads that are the change's (prowner.py); true: the others too, which can only
    # count as "already in the code"
    "pr_prove_near": False,
    # the lead prover (prover.py): a replica of each lead no verifier measured, measured in the sandbox and reviewed
    "prove": True,          # every paid scan proves the leads no verifier measured (a free pass never does)
    "prove_tier": "opus",   # the prover's model tier
    "review_tier": "opus",  # the replica reviewer's model tier (a separate call that never sees the measurement)
    "review": True,         # false: a measured replica stays "Measured, not reviewed yet", never proven
    # the hunt's ratings whose leads the prover takes: worth_doing, negligible (a comma list), or all. The others stay
    # proposed, not measured; any one is proved on demand (`codecop prove --lead H5`, the console, the API, MCP)
    "prove_matters": "worth_doing",
    "prove_budget_usd": 12.0,   # every prover, repair and review call together (est. at API rates), within the run budget
    "prove_call_usd": 3.0,      # the most one call may spend
    "max_prove_leads": 12,      # leads proved, best first
    # proofs the plan keeps money for before the hunt has answered (then: the leads it rated worth doing, at most this many)
    "prove_plan_leads": 3,
    "prove_attempts": 2,        # the prover's call plus repair calls that get the sandbox's or the checker's error text
    "prove_parallel": 3,        # leads whose agent calls run side by side (one replica measures at a time)
    "prove_sessions_max": 40,   # the most sessions a concurrent replica may start
    "prove_repeats": 3,         # concurrent runs before and after
    "prove_max_attempts": 20,   # the most attempts a replica's own retry may make
    "prove_seconds": 180,       # sandbox time per lead
    # a concurrent end state any serial order of the sessions gives is legal: the most orders compared (past it a sample)
    "prove_serial_orders": 24,
    "prove_tool_calls": 45,     # the reading budget each prompt states
    "review_tool_calls": 30,
}
# the transaction scenarios a lead can enter as a candidate (their verifier and the rule's own safety checks)
SCENARIOS = ("check_then_insert", "read_modify_write", "next_number", "act_without_claim")
VERTICALS = ("perf",) + SCENARIOS + ("capped_read", "id_list", "long_transaction", "tenancy", "other")
NOT_MEASURED = "proposed, not measured"
RATINGS = ("worth_doing", "negligible")
AT = {"type": ["string", "null"], "description": "path:line relative to the repository root"}
SCHEMA = {"type": "object", "properties": {
    "leads": {"type": "array", "items": {"type": "object", "properties": {
        "id": {"type": "string"}, "vertical": {"type": "string", "enum": list(VERTICALS)},
        "scenario": {"type": "string", "enum": list(SCENARIOS) + ["none"]}, "title": {"type": "string"},
        "read_at": AT, "write_at": AT, "act_at": AT, "entry_point": AT, "more_at": {"type": "array", "items": {"type": "string"}},
        "tables": {"type": "array", "items": {"type": "string"}}, "columns": {"type": "array", "items": {"type": "string"}},
        "status_field": {"type": ["string", "null"]}, "status_refused": {"type": "array", "items": {"type": "string"}},
        "status_written": {"type": ["string", "null"]}, "library": {"type": "string"}, "spans_files": {"type": "boolean"},
        "why": {"type": "string"}, "trigger": {"type": "string"}, "proof_sketch": {"type": "string"},
        "matters": {"type": "string", "enum": ["worth_doing", "negligible"]},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]}},
        "required": ["id", "vertical", "scenario", "title", "why", "matters", "confidence"]}},
    "not_read": {"type": "string"}}, "required": ["leads"]}

budget.register_queue_kind("hunt", step="hunt", label="code read for leads", next_step="ask_agent_to_hunt", items_per_call=1,
                           cost=(0.7, 3.0))


def settings_of(config: dict | None) -> dict:
    """`[hunt]` over the defaults; numbers must be zero or more."""
    raw = (config or {}).get("hunt") or {}
    out = dict(SETTINGS)
    for k, v in raw.items():
        if k not in SETTINGS:
            continue
        if k == "prove_matters":
            got = [str(x).strip() for x in (v if isinstance(v, list) else str(v).split(",")) if str(x).strip()]
            if not got or set(got) - set(RATINGS) - {"all"}:
                raise ValueError(f"hunt.prove_matters must be all or a list of {', '.join(RATINGS)}.")
            out[k] = ",".join(got)
        elif isinstance(SETTINGS[k], bool):
            out[k] = bool(v)
        elif isinstance(SETTINGS[k], (int, float)):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
                raise ValueError(f"hunt.{k} must be a number of zero or more.")
            out[k] = type(SETTINGS[k])(v)
        else:
            out[k] = str(v)
    return out


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load(out_dir: Path) -> dict | None:
    try:
        doc = json.loads((Path(out_dir) / FILE).read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) and isinstance(doc.get("leads"), list) else None


def save(out_dir: Path, doc: dict) -> None:
    from . import huntscope
    huntscope.trim(out_dir, doc)        # a pull request's scan keeps the leads in the change alone
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    (Path(out_dir) / FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False))


def commit_of(out_dir: Path) -> str:
    try:
        return str((json.loads((Path(out_dir) / "inventory.json").read_text()).get("repo") or {}).get("commit") or "")
    except (OSError, ValueError):
        return ""


def _inventory(out_dir: Path) -> dict:
    try:
        return json.loads((Path(out_dir) / "inventory.json").read_text())
    except (OSError, ValueError):
        return {}


def _extra(settings: dict) -> list:
    """What a stored hunt's reuse depends on besides the code: the prompt and the settings it states."""
    return [PROMPT_VERSION] + [settings.get(k) for k in ("tier", "passes", "max_leads", "tool_calls")]


def answered(out_dir: Path, settings: dict | None = None) -> bool:
    """A hunt with this prompt is in the out dir for this commit, or (`[hunt] reuse`) for code that did not change since
    (proofdeps.hunt_unchanged): a re-run never pays again."""
    from . import huntscope, proofdeps
    doc = load(out_dir)
    if not doc or doc.get("prompt_version") != PROMPT_VERSION or doc.get("source") != "agent":
        return False
    if doc.get("scope_key", "") != huntscope.key(out_dir):
        return False
    if doc.get("commit") == commit_of(out_dir):
        return True
    st = settings or SETTINGS
    inv = _inventory(out_dir)
    root = (inv.get("repo") or {}).get("root")
    return bool(st.get("reuse", True) and root) and proofdeps.hunt_unchanged(Path(root), inv, doc.get("deps"), _extra(st))


def mark_reused(out_dir: Path) -> dict | None:
    """A stored hunt taken for this commit: it says so, with the commit and run it was asked in. Returns that note."""
    doc = load(out_dir)
    now_commit = commit_of(out_dir)
    if not doc or doc.get("commit") == now_commit:
        return (doc or {}).get("reused_from")
    doc["reused_from"] = doc.get("reused_from") or {"commit": doc.get("commit"), "run": doc.get("run") or "", "generated_at": doc.get("generated_at")}
    doc["commit"] = now_commit
    save(out_dir, doc)
    return doc["reused_from"]


def _kept(old: dict | None, root: Path) -> list[dict]:
    """The leads of a stored hunt whose cited files did not change: still a read of the same code, kept with their ids
    (and so their proofs) when the hunt is asked again."""
    from . import proofdeps
    if not old or old.get("source") != "agent" or old.get("prompt_version") != PROMPT_VERSION:
        return []
    out = []
    for ld in old.get("leads") or []:
        if ld.get("deps") and proofdeps.digest(root, proofdeps.lead_files(ld)) == ld["deps"]:
            out.append({**{k: v for k, v in ld.items() if k not in ("taken", "not_taken", "proof", "not_proved", "outcome")},
                        "kept_from": ld.get("kept_from") or str(old.get("commit") or "")[:12]})
    return out


def _with_kept(kept: list[dict], new: list[dict], window: int) -> list[dict]:
    """The kept leads first, then the new ones not at a kept lead's site, numbered after them."""
    if not kept:
        return new
    out = list(kept)
    n = max([int(ld["id"][1:]) for ld in kept if re.fullmatch(r"H\d+", str(ld.get("id")))] + [len(kept)])
    for ld in new:
        if any(f == g and abs(a - b) <= window for f, a in _sites(ld) for k in kept for g, b in _sites(k)):
            continue
        n += 1
        out.append({**ld, "id": f"H{n}"})
    return out


def smaller(settings: dict, usd: float, per_pass: tuple | None = None) -> dict:
    """The settings of a smaller pass that fits `usd`: its cap, and tool calls and leads in proportion to what a pass
    costs (the middle of the estimator's range for one pass, else the cap)."""
    mid = (float(per_pass[0]) + float(per_pass[1])) / 2 if per_pass else float(settings["budget_usd"])
    share = max(min(usd / max(mid, 0.01), 1.0), 0.0)
    return {**settings, "budget_usd": round(usd, 2), "passes": 1, "tool_calls": max(int(int(settings["tool_calls"]) * share), 10),
            "max_leads": max(int(int(settings["max_leads"]) * share), 3)}


def rest_passes(out_dir: Path, settings: dict) -> int:
    """A top-up (`codecop scan --top-up`): the continuation passes the entry points no hunt read need (huntplan), when a
    stored hunt of this commit exists; else 0."""
    from . import huntplan
    if not answered(out_dir, settings):
        return 0
    u = huntplan.unread(out_dir)
    from . import sizeplan
    if sizeplan.scope(out_dir) is not None:
        # a step of the size plan: its area's reading plan in passes of a pass's size (what the plan priced it at), not
        # at the plan files earlier whole-repository passes happened to open each (they spread over every area)
        from .budget import AGENT_DEFAULTS as A
        return huntplan.passes_for(len(u["rows"]), max(int(A["pass_max_files"]) - int(A["pass_base_files"]), 1), int(settings["tool_calls"]))
    return huntplan.passes_for(len(u["rows"]), u["per_pass"], int(settings["tool_calls"]))


def queue_items(out_dir: Path, settings: dict, top_up: bool = False) -> list[dict]:
    """The hunt's one budget item, when it is on and not answered for this code (a top-up: its continuation passes)."""
    if not settings["on"]:
        return []
    if answered(out_dir, settings):
        n = rest_passes(out_dir, settings) if top_up else 0
        return [budget.item("hunt", "hunt", label="read the entry points no hunt read", path=True, score=10.0, units=n,
                            why="the reading plan's files no pass opened")] if n else []
    n = max(int(settings["passes"]), 1)
    if n > 1 and budget.pr_scan():
        # a pull request: one item per pass, so the budget buys as many passes over the change as it covers, first
        return [budget.item("hunt", f"hunt:{i + 1}", label=f"read the change, pass {i + 1} of {n}", path=True, score=10.0 - i / 100,
                            why="the change's code read for leads; their leads are measured first") for i in range(n)]
    return [budget.item("hunt", "hunt", label="read the code for leads", path=True, score=10.0, units=n,
                        why="reads of the entry points; their leads are measured first")]


def prompt(settings: dict) -> str:
    from .rank import load_prompt
    return load_prompt("hunt").replace("{tool_calls}", str(int(settings["tool_calls"]))).replace("{max_leads}", str(int(settings["max_leads"])))


# --- the leads -----------------------------------------------------------------------------------------------------------

def clean(output: dict, root: Path, settings: dict) -> tuple[list[dict], int]:
    """The agent's leads with every location checked (heat.cited): a location that does not exist is dropped; a lead
    left with none is dropped. Returns (leads, dropped)."""
    from .heat import cited
    out, dropped = [], 0
    for raw in (output or {}).get("leads") or []:
        if not isinstance(raw, dict) or not raw.get("title"):
            dropped += 1
            continue
        lead = {k: raw.get(k) for k in SCHEMA["properties"]["leads"]["items"]["properties"] if raw.get(k) not in (None, "", [])}
        for k in ("read_at", "write_at", "act_at", "entry_point"):
            if k in lead:
                got = cited(root, lead[k])
                if got:
                    lead[k] = got
                else:
                    lead.setdefault("uncited", []).append(str(lead.pop(k))[:200])
        if "more_at" in lead:
            lead["more_at"] = [c for c in (cited(root, x) for x in lead["more_at"] if isinstance(x, str)) if c]
        if not any(lead.get(k) for k in ("read_at", "write_at", "act_at", "entry_point", "more_at")):
            dropped += 1
            continue
        if lead.get("scenario") not in SCENARIOS:
            lead["scenario"] = "none"
        lead["id"] = str(lead.get("id") or f"H{len(out) + 1}")[:12]
        out.append(lead)
        if len(out) >= int(settings["max_leads"]):
            break
    return out, dropped


def _sites(lead: dict) -> list[tuple[str, int]]:
    return [_split(lead[k]) for k in ("read_at", "write_at", "act_at") if lead.get(k)] or \
        [_split(x) for x in ([lead.get("entry_point")] if lead.get("entry_point") else []) + list(lead.get("more_at") or [])[:1]]


def merge(passes: list[list[dict]], window: int) -> list[dict]:
    """The leads of several passes, one per site: a later lead whose statement (read, write or act, else its first
    location) is within `window` lines of a kept lead's in the same file is the same lead (the kept one gains `passes`)."""
    out: list[dict] = []
    for n, leads in enumerate(passes, 1):
        for ld in leads:
            mine = _sites(ld)
            same = next((k for k in out if any(f == g and abs(a - b) <= window for f, a in mine for g, b in _sites(k))), None)
            if same is not None:
                same["passes"] = sorted(set(same.get("passes") or []) | {n})
                continue
            out.append({**ld, "passes": [n]})
    for i, ld in enumerate(out, 1):
        ld["id"] = f"H{i}" if len(passes) > 1 else ld["id"]
    return out


def ask(root: Path, out_dir: Path, runner, settings: dict, log=None, rest: int = 0, files=None) -> dict:
    """The hunt's calls, `passes` of them (through the runner it is given: the run's BudgetRunner in a scan, so every
    pass is in the ledger), all within `budget_usd`; their leads merged one per site. Writes and returns hunt.json. A
    pass that fails after an earlier one answered keeps what was answered. `rest`: a top-up's continuation, that many
    passes over the reading plan's files no pass opened (huntplan), each within `budget_usd`; the stored leads and
    reads are kept."""
    from . import huntplan, huntscope, proofdeps
    say = log or (lambda t: None)
    cap = (float(settings["budget_usd"]) * (rest or 1)) or None
    old = load(out_dir) if settings.get("reuse", True) or rest else None
    got, spent, dropped, models, turns, not_read, reads = [], 0.0, 0, [], 0, "", []
    plan_meta: dict = {}
    for n in range(rest or max(int(settings["passes"]), 1)):
        left = None if cap is None else round(cap - spent, 4)
        if left is not None and left <= 0:
            say(f"hunt: pass {n + 1} not asked ([hunt] budget_usd ${cap:.2f} spent)")
            break
        plan_text, meta = huntplan.for_pass(out_dir, "hunt", int(settings.get("plan_files") or 0), rest=bool(rest),
                                            also_read={proofdeps._rel(Path(root), str(p)) for p in reads}, files=files)
        if rest and not meta.get("listed"):
            break
        plan_meta = plan_meta or meta
        if hasattr(runner, "tell"):
            runner.tell("hunt", 1)
        try:
            result = runner.run(prompt(settings) + huntscope.prompt(out_dir) + plan_text, SCHEMA, Path(root),
                                model=settings["tier"] or None, max_budget_usd=min(left, float(settings["budget_usd"]) or left)
                                if left is not None else None)
        except Exception:
            if not got:
                raise
            say(f"hunt: pass {n + 1} stopped; the leads of the passes before it are kept")
            break
        leads, d = clean(getattr(result, "output", None) or {}, Path(root), settings)
        got.append(leads)
        dropped += d
        spent += float(getattr(result, "cost_usd", 0) or 0)
        models.append(getattr(result, "model", ""))
        turns += int(getattr(result, "turns", 0) or 0)
        not_read = not_read or str(((getattr(result, "output", None) or {}).get("not_read")) or "")[:400]
        reads += list(getattr(result, "reads", None) or [])
    if rest and (not got or old is None):
        return old or {}
    if files is not None:       # a reading pass after the planned ones (readmore.py): the stored plan's meta stays
        plan_meta = old.get("plan") or {}
    leads = merge(got, int(settings["site_window"]))[:max(int(settings["max_leads"]) * len(got), 1)]
    for ld in leads:
        ld["deps"] = proofdeps.digest(Path(root), proofdeps.lead_files(ld))
    kept = _kept(old, Path(root))
    leads = _with_kept(kept, leads, int(settings["site_window"]))
    run = proofdeps.run_id_of(runner)
    before = old if rest else {}
    if rest:        # a continuation: what the stored hunt opened stays read
        reads += list(((old.get("deps") or {}).get("files") or []))
    doc = {"schema_version": 1, "generated_at": now(), "source": "agent", "prompt_version": PROMPT_VERSION, "commit": commit_of(out_dir),
           "run": run, "model": ", ".join(dict.fromkeys(m for m in models if m)), "passes": len(got) + int(before.get("passes") or 0),
           "cost_usd": round(spent + float(before.get("cost_usd") or 0), 4), "turns": turns + int(before.get("turns") or 0),
           "scope_key": huntscope.key(out_dir), "dropped_uncited": dropped, "not_read": not_read, "kept": len(kept), "leads": leads,
           **({"plan": plan_meta} if plan_meta else {}), **({"continued": int(before.get("continued") or 0) + len(got)} if rest else {}),
           "deps": proofdeps.hunt(Path(root), _inventory(out_dir), reads, leads, _extra(settings))}
    save(out_dir, doc)
    say(f"hunt: {len(doc['leads'])} lead(s) from {len(got)} pass(es), {dropped} dropped (no cited line exists), est. ${doc['cost_usd']:.2f}"
        + (f"; {len(kept)} kept from the last hunt (their cited files did not change)" if kept else "")
        + (f"; {len(doc['out_of_scope'])} outside the change, set apart" if doc.get("out_of_scope") else ""))
    return doc


def from_file(root: Path, out_dir: Path, path: Path, settings: dict) -> dict:
    """Leads from a file (the agent's output shape, or a hunt.json) instead of asking: checked the same way, no spend."""
    raw = json.loads(Path(path).read_text())
    leads, dropped = clean(raw if isinstance(raw, dict) else {"leads": raw}, Path(root), {**settings, "max_leads": 10_000})
    doc = {"schema_version": 1, "generated_at": now(), "source": "file", "prompt_version": PROMPT_VERSION, "commit": commit_of(out_dir),
           "model": "", "cost_usd": 0.0, "dropped_uncited": dropped, "leads": leads}
    save(out_dir, doc)
    return doc


# --- leads into a kind's candidates (kinds/pipeline.candidates) ---------------------------------------------------------

def _split(at: str) -> tuple[str, int]:
    f, _, line = str(at or "").rpartition(":")
    return f, int(line) if line.isdigit() else 0


def _near(idx, at: str, ops: tuple, window: int) -> dict | None:
    """The inventory statement of `ops` nearest the cited line (within `window` lines of its span), else None."""
    f, line = _split(at)
    if not f or not line:
        return None
    best = None
    for s in idx.by_file.get(f, []):
        if (s.get("statement") or "") not in ops:
            continue
        a, b = int(s.get("line") or 0), int(s.get("end_line") or s.get("line") or 0)
        d = 0 if a <= line <= b else min(abs(line - a), abs(line - b))
        if d <= window and (best is None or d < best[0]):
            best = (d, s)
    return best[1] if best else None


def candidates(k, ctx, cands: list[dict]) -> list[dict]:
    """The kind's candidates with the leads of `<out>/hunt.json` it can measure: a rule candidate at a lead's statement
    is tagged (measured first); else one is built from the lead's statements, after the rule's own safety checks. Each
    lead's disposition is written back to hunt.json. Never raises: the rules' candidates are returned as they were."""
    if k.name in ("loop", "calls"):         # a general lead's blocking call in async code (generalhunt.py)
        from . import generalhunt
        return generalhunt.candidates(k, ctx, cands)
    if k.name != "transaction":
        return cands
    doc = load(ctx.out_dir)
    if not doc or not doc["leads"]:
        return cands
    try:
        return _transaction(ctx, cands, doc)
    except Exception as e:      # noqa: BLE001 -- a lead must never lose the rules' candidates
        ctx.say(f"hunt: leads not taken ({type(e).__name__}: {e})")
        return cands


def _transaction(ctx, cands: list[dict], doc: dict) -> list[dict]:
    from .kinds.transaction import rules
    from . import cli
    window = int(settings_of(cli.load_config(Path(ctx.root)))["site_window"])
    inv = ctx.inventory or {}
    idx = rules.Index(inv)
    catalog = rules.load_catalog(ctx.out_dir, ctx.settings)
    blocks = [s for s in ctx.sites() if s.get("shape") == "tx" and not s.get("is_test")]
    for b in blocks:
        b.setdefault("steps", rules.block_steps(b, idx))
    src = rules._Source(Path(ctx.root))
    out = list(cands)
    # the prover's results (prover.attach) are kept: only attach drops one, when its proof no longer holds
    proved = {ld["id"]: ld["taken"] for ld in doc["leads"] if (ld.get("taken") or {}).get("from") == "prover"}
    for lead in doc["leads"]:
        if lead.get("pass") == "general":       # the general pass's leads: generalhunt.py and generalprove.py
            continue
        lead.pop("taken", None)
        lead.pop("not_taken", None)
        sc = lead.get("scenario")
        if sc not in SCENARIOS:
            lead["not_taken"] = "no verifier measures this kind of lead yet"
            continue
        r_at = lead.get("read_at") or ""
        rule = next((c for c in out if c.get("scenario") in (sc, sc + "_cliff") and _at_lead(c, idx, r_at, lead, window)), None)
        if rule is not None:
            rule.setdefault("hunt", lead["id"])
            lead["taken"] = {"kind": "transaction", "candidate": rule["id"], "scenario": rule["scenario"], "from": "rule"}
            continue
        built, why = BUILD[sc](lead, idx, inv, catalog, blocks, src, Path(ctx.root), window)
        if built is None:
            lead["not_taken"] = why
            continue
        built["hunt"] = lead["id"]
        if any(c["id"] == built["id"] for c in out):
            lead["taken"] = {"kind": "transaction", "candidate": built["id"], "scenario": sc, "from": "rule"}
            continue
        out.append(built)
        lead["taken"] = {"kind": "transaction", "candidate": built["id"], "scenario": sc, "from": "hunt"}
    for lead in doc["leads"]:
        if lead["id"] in proved:        # as prover.attach: the replica's finding is the lead's
            lead["taken"] = proved[lead["id"]]
            lead.pop("not_taken", None)
    save(ctx.out_dir, doc)
    return out


def _at_lead(c: dict, idx, r_at: str, lead: dict, window: int) -> bool:
    f, line = _split(r_at)
    if not f:
        f, line = _split(lead.get("write_at") or lead.get("act_at") or "")
    if not f or c.get("file") != f:
        return False
    r = _near(idx, r_at, ("select",), window) if r_at else None
    if r is not None and c.get("origin_site") == r.get("id"):
        return True
    lines = [int(c.get("line") or 0)] + [int(s.get("line") or 0) for s in c.get("steps") or [] if s.get("line")]
    return any(abs(x - line) <= window for x in lines if x)


def _lines(src, file: str, a: int, b: int) -> list[str]:
    return src.lines(file)[max(a - 1, 0):max(b, a)]


def _fn_lines(src, q: dict) -> list[str]:
    """The lines of the function holding the statement."""
    from .kinds.transaction import shapes
    lines = src.lines(q["file"])
    f = shapes.enclosing(shapes.functions(lines, q.get("language") or ""), int(q["line"]) - 1)
    return lines[f["start"]:f["end"] + 1] if f else lines[max(int(q["line"]) - 30, 0):int(q["line"]) + 30]


def _serializable(blocks: list[dict], *qs: dict) -> bool:
    for b in blocks:
        if (b.get("isolation") or "").upper().startswith(("SERIALIZABLE", "REPEATABLE")) and any(
                b["file"] == q["file"] and int(b["line"]) <= int(q["line"]) <= int(b.get("end_line") or b["line"]) for q in qs):
            return True
    return False


def _why(lead: dict) -> str:
    return f"proposed by the hunt ({lead['id']}): {str(lead.get('title') or '')[:160]}"


def _check_insert(lead, idx, inv, catalog, blocks, src, root, window):
    from .kinds.transaction import check_insert, rules
    r = _near(idx, lead.get("read_at") or "", ("select",), window)
    w = _near(idx, lead.get("write_at") or "", ("insert",), window)
    if r is None or w is None:
        return None, "no read and insert statement of the inventory at the cited lines"
    if (r.get("engine") or "") not in ("postgres", ""):
        return None, f"no check-then-insert sandbox for {r.get('engine')}"
    group = list({id(q): q for q in idx.of_function(r["file"], r.get("symbol") or "") + idx.of_function(w["file"], w.get("symbol") or "")
                  + [r, w]}.values())
    in_block = {(b["file"], st["line"]): b for b in blocks for st in b.get("steps") or [] if not st.get("via")}
    counts: dict = {}
    # the rule's own check; where it reads the code between the read and the insert (the result tested), the lead says
    # so: only the unique-violation catch after the insert is read again, in the insert's own function
    keys = check_insert._pair(r, w, group, in_block, inv, catalog, root, {}, counts)
    if keys is None and set(counts) == {"check_insert_result_not_tested"}:
        if any(check_insert.CAUGHT.search(ln) for ln in _fn_lines(src, w)):
            return None, "the rule's check: the code catches a unique violation of the insert (already safe)"
        a = check_insert.analyze(check_insert.named(check_insert.values_named(r.get("sql") or "", {}))[0], "postgres")
        keys = sorted({c for c in check_insert._eq_params(a, a["main"]).values()}, key=str.lower) or None
    if keys is None:
        return None, "the rule's check set it aside: " + (", ".join(sorted(counts)) or "not a keyed read then an insert of that key")
    t = rules.bare((r.get("tables") or [""])[0])
    return rules.candidate("check_then_insert", file=r["file"], line=r["line"], symbol=r.get("symbol") or "", text=f"{r.get('sql')}|{w.get('sql')}",
                           engine=r.get("engine") or "postgres", why=_why(lead), site=None, read_sql=r.get("sql"), insert_sql=w.get("sql"),
                           insert_line=w.get("line"), key_columns=keys, tables=[t], origin_site=r.get("id"),
                           steps=[rules.step_of(r), {"line": None, "op": "other", "what": "none found"}, rules.step_of(w)]), ""


def _rmw(lead, idx, inv, catalog, blocks, src, root, window):
    from .kinds.transaction import rules
    r = _near(idx, lead.get("read_at") or "", ("select",), window)
    w = _near(idx, lead.get("write_at") or "", ("update",), window)
    if r is None or w is None:
        return None, "no read and update statement of the inventory at the cited lines (an ORM object saved is not one)"
    rsql, wsql = r.get("sql") or "", w.get("sql") or ""
    t = rules.bare((r.get("tables") or [""])[0])
    if rules.bare((w.get("writes") or w.get("tables") or [""])[0]) != t:
        return None, "the read and the write are not on one table"
    if rules.lock_of(rsql):
        return None, "the rule's check: the read takes a row lock (already safe)"
    sm = rules.SET_PARAM.search(wsql)
    hit = [c for c, _ in rules.RMW_SET.findall(sm.group(1))] if sm else []
    if not hit:
        return None, "the write sets no column from a value of the code (an atomic update in SQL is not a lost update)"
    if any(re.search(rf"\b{re.escape(c)}\"?\s*(?:=\s*(?:{rules.RMW_PARAM}|'|\d)|IS\s+NULL\b|IN\s*\()", rules._where(wsql), re.I)
           for c in re.findall(r"\b(\w+)\"?\s*=", sm.group(1))):
        return None, "the rule's check: the write compares the value it replaces (compare-and-set: already safe)"
    if _serializable(blocks, r, w):
        return None, "the rule's check: serializable or repeatable read (already safe)"
    if (r["file"] == w["file"] and src.locked_before(r, w["line"])) or any(rules.LOCK_TAKEN.search(ln) for ln in _fn_lines(src, w)
                                                                            if r["file"] != w["file"]):
        return None, "the rule's check: a lock is taken before the write (already safe)"
    want = [c.lower() for c in lead.get("columns") or []]
    col = next((c for c in hit if c.lower() in want), None) or next((c for c in hit if rules.COUNTER.search(c)), None) or hit[0]
    return rules.candidate("read_modify_write", file=r["file"], line=r["line"], symbol=r.get("symbol") or "", text=rsql + wsql,
                           engine=r.get("engine") or "", why=_why(lead), read_sql=rsql, write_sql=wsql, column=col, tables=[t],
                           origin_site=r.get("id"),
                           steps=[rules.step_of(r), {"line": None, "op": "other", "what": "compute"}, rules.step_of(w)]), ""


def _next_number(lead, idx, inv, catalog, blocks, src, root, window):
    from .kinds.transaction import next_number as nn, rules
    from .kinds.transaction.bind import definition
    from .kinds.transaction.check_insert import unique_sets
    r = _near(idx, lead.get("read_at") or "", ("select",), window)
    if r is None:
        return None, "no read statement of the inventory at the cited line"
    if (r.get("engine") or "") not in ("postgres", ""):
        return None, f"no numbering sandbox for {r.get('engine')}"
    if rules.lock_of(r.get("sql") or ""):
        return None, "the rule's check: the read takes a row lock (the rule counts it as safe)"
    lr = nn.last_read(r.get("sql") or "")
    if not lr:
        return None, "the read is not a highest-value read (max(), or ORDER BY .. DESC LIMIT 1)"
    T, C = rules.bare((r.get("tables") or [""])[0]), lr["column"]
    w = _near(idx, lead.get("write_at") or "", ("insert", "update"), window)
    if w is None or not nn._written(w, C) or rules.bare((w.get("writes") or w.get("tables") or [""])[0]) != T:
        return None, f"no write of {T}.{C} in the inventory at the cited line"
    guard = nn._guarded(_fn_lines(src, r) + (_fn_lines(src, w) if (w["file"], w.get("symbol")) != (r["file"], r.get("symbol")) else []),
                        nn._model_names(r, T))
    if guard:
        return None, f"the rule's check: the creates are {guard} (already safe)"
    d = definition(T, inv, catalog, "postgres") or {}
    col = next((c for c in d.get("columns") or [] if c["name"].lower() == C.lower()), None)
    if col is None or col["family"] not in ("int", "text"):
        return None, f"{T}.{C} is not a number or text column of a defined table"
    key = next((sorted(u) for u in unique_sets(T, inv, catalog, d.get("create_sql") or "") if C.lower() in u), None)
    in_tx = any(b["file"] == q["file"] and int(b["line"]) <= int(q["line"]) <= int(b.get("end_line") or b["line"]) for b in blocks for q in (r, w))
    return rules.candidate("next_number", file=r["file"], line=r["line"], symbol=r.get("symbol") or "", text=f"{r.get('sql')}|{C}",
                           engine="postgres", why=_why(lead), site=None, form="code", read_sql=r.get("sql"), column=C, family=col["family"],
                           width=nn._width(_fn_lines(src, r)), unique=key or [], write=(w.get("statement") or "insert").lower(),
                           write_site=w.get("id"), write_at=f"{w['file']}:{w['line']}", in_tx=in_tx, tables=[T], origin_site=r.get("id"),
                           steps=[rules.step_of(r), {"line": None, "op": "other", "what": "plus one"}, rules.step_of(w)]), ""


def _claim(lead, idx, inv, catalog, blocks, src, root, window):
    from .kinds.transaction import claim, rules
    r = _near(idx, lead.get("read_at") or "", ("select",), window)
    if r is None:
        return None, "no read statement of the inventory at the cited line"
    key = claim._keyed_one_row(r)
    if not key:
        return None, "the read is not one row by key, unlocked"
    field, refused, written = lead.get("status_field"), [str(x) for x in lead.get("status_refused") or []], lead.get("status_written")
    af, al = _split(lead.get("act_at") or "")
    wf, wl = _split(lead.get("write_at") or "")
    if not field or not refused or not written or not al:
        return None, "the lead names no status field, refused values, written value and act line"
    # the rule's checks between the read and the act: a claim or a lock first, an idempotency key on the act
    between = _lines(src, af, int(r["line"]) + 1, al) if af == r["file"] and al > int(r["line"]) else _lines(src, af, max(al - 40, 1), al)
    if any(claim.CLAIMED.search(ln) and (field in ln or "claim" in ln.lower() or "update" in ln.lower()) for ln in between):
        return None, "the rule's check: the row is claimed or locked before the act (already safe)"
    if any(re.search(r"idempoten", ln, re.I) for ln in _lines(src, af, max(al - 3, 1), al + 3)):
        return None, "the rule's check: the act carries an idempotency key (already safe)"
    T = (r.get("tables") or [""])[0]
    act_text = claim._act_name(src.lines(af)[al - 1] if 0 < al <= len(src.lines(af)) else "", r.get("language") or "")
    return rules.candidate("act_without_claim", file=r["file"], line=r["line"], symbol=r.get("symbol") or "", text=f"{T}.{field}:{lead['id']}",
                           engine=r.get("engine") or "", site=None, why=_why(lead), read_sql=r.get("sql"), read_site=r.get("id"), key=key,
                           field=field, refused=refused, allowed=[], written=str(written), act_line=al, act_text=act_text,
                           write_line=wl or None, tables=[T], origin_site=r.get("id"),
                           steps=[rules.step_of(r), {"line": None, "op": "other", "what": "status tested"},
                                  {"line": al, "op": "call", "what": "act"}, {"line": wl or None, "op": "update", "table": T}]), ""


BUILD = {"check_then_insert": _check_insert, "read_modify_write": _rmw, "next_number": _next_number, "act_without_claim": _claim}


# --- the leads list: CLI, MCP, bundle -------------------------------------------------------------------------------------

def view(out_dir: Path) -> dict | None:
    """hunt.json with each lead's outcome: the measured finding's (kind stage file) when a verifier took it, else
    not_judged "proposed, not measured" with the reason no verifier took it."""
    doc = load(out_dir)
    if doc is None:
        return None
    from .kinds import pipeline
    found = {}
    for name in {(ld.get("taken") or {}).get("kind") for ld in doc["leads"]} - {None}:
        for f in (pipeline.load(out_dir, name) or {}).get("findings") or []:
            found[(name, f.get("id"))] = f
    reported = _reported(out_dir) if found else {}
    from .likely import by_lead
    tier = by_lead(out_dir)         # what the two reviews of a lead no sandbox measured said (likely.py)
    leads = []
    also: dict[str, list[str]] = {}
    for ld in doc["leads"]:
        if ld.get("same_as"):
            also.setdefault(ld["same_as"], []).append(ld["id"])
    for ld in doc["leads"]:
        if ld.get("same_as"):       # the other pass's lead on the same bug: shown once, at its twin (generalhunt.same_bug)
            continue
        t = ld.get("taken") or {}
        f = found.get((t.get("kind"), t.get("candidate"))) if t else None
        o = (f or {}).get("outcome") or {}
        r = reported.get((t.get("kind"), t.get("candidate"))) if f else None
        if r and o.get("state") in (r.get("state"), ((r.get("evidence") or {}).get("was") or {}).get("state")):
            o = r       # the report's outcome, after the review of the measured fix (sceptic.py): one answer everywhere
        elif o.get("state") == "fixed":
            # the review of this measured fix has not run (no report since, or the scan stopped before it): never fixed here
            from .sceptic import outcome_for
            o = outcome_for(f, None, "review_not_run")
        if also.get(ld["id"]):
            ld = {**ld, "also": also[ld["id"]]}
        if f and o.get("state"):
            from . import reproduction
            status = reproduction.result({"outcome": o})
            if isinstance(ld.get("proof"), dict) and "reproduced" in ld["proof"]:
                proof = {**ld["proof"], "reproduced": False, "repair_verified": False, **status}
                if ld["proof"].get("repair_verified") and not proof["repair_verified"]:
                    ev = o.get("evidence") or {}
                    proof["words"] = reproduction.label(status) if status else o.get("reason", "")
                    proof["why"] = ev.get("not_measured") or ev.get("why") or proof["words"]
                ld = {**ld, "proof": proof}
            m = ((f.get("proof") or {}).get("measures") or [{}])[0]
            out = {**status, "state": o["state"], "reason": o.get("reason") or "", "finding": f.get("id"), "title": f.get("title") or "",
                   "measure": {k: m.get(k) for k in ("name", "before", "after") if m.get(k) is not None}}
        else:
            why = ld.get("not_taken") or ("taken by the verifier, not run yet" if t else "")
            out = {"state": "not_judged", "reason": "transaction.claimed", "words": NOT_MEASURED,
                   "why": "; ".join(x for x in (why, f"not proved: {ld['not_proved']}" if ld.get("not_proved") else "") if x)}
        leads.append({**ld, "outcome": out, **({"likely": tier[ld["id"]]} if ld.get("id") in tier else {})})
    states: dict = {}
    for ld in leads:
        states[ld["outcome"]["state"]] = states.get(ld["outcome"]["state"], 0) + 1
    return {**{k: v for k, v in doc.items() if k != "leads"}, "leads": leads,
            "summary": {"leads": len(leads), "taken": sum(1 for ld in leads if ld.get("taken")), "states": states}}


def _reported(out_dir: Path) -> dict:
    """The report's outcome of each kind finding (findings.json), by (kind, id): the review of a measured fix
    (sceptic.py) may have moved it since the kind's stage file was written."""
    try:
        data = json.loads((Path(out_dir) / "findings.json").read_text())
    except (OSError, ValueError):
        return {}
    return {(f.get("kind"), f.get("id")): f["outcome"] for f in (data.get("findings") or []) if isinstance(f, dict)
            and f.get("kind") and isinstance(f.get("outcome"), dict) and f["outcome"].get("state")}


UPLOAD_FIELDS = ("id", "vertical", "scenario", "title", "read_at", "write_at", "act_at", "entry_point", "tables", "library",
                 "spans_files", "why", "trigger", "matters", "confidence", "taken", "not_taken", "outcome", "proof",
                 # a general lead (generalhunt.py)
                 "pass", "function_at", "function", "inputs", "expected", "actual", "proof_route", "pinned_by_test",
                 # the other pass's leads on the same bug (generalhunt.same_bug): proved and shown once, here
                 "also",
                 # the checklist pass's class (checklist.py) and the tier's two reviews (likely.py)
                 "check", "likely")


def for_upload(out_dir: Path) -> dict | None:
    v = view(out_dir)
    if not v:
        return None
    return {"schema_version": 1, "generated_at": v.get("generated_at"), "source": v.get("source"), "model": v.get("model"),
            "cost_usd": v.get("cost_usd"), "summary": v["summary"], **({"reused_from": v["reused_from"]} if v.get("reused_from") else {}),
            "leads": [{k: ld[k] for k in UPLOAD_FIELDS if k in ld} for ld in v["leads"]][:200]}


def lines(v: dict | None) -> list[str]:
    """The leads list as plain lines (CLI and MCP)."""
    if not v:
        return ["No hunt in this out dir. A paid scan hunts once ([hunt] on), or run `codecop hunt`."]
    s = v["summary"]
    r = v.get("reused_from") or {}
    out = [f"Hunt ({v.get('source')}{', ' + v['model'] if v.get('model') else ''}, est. ${float(v.get('cost_usd') or 0):.2f}"
           + (f", reused: asked in run {r.get('run') or r.get('generated_at')} at commit {str(r.get('commit') or '')[:12]}, the code it read "
              "did not change, nothing spent now" if r else "") + "): "
           f"{s['leads']} lead(s), {s['taken']} taken by a verifier. A lead is never a finding: only a measurement decides."]
    if v.get("out_of_scope"):
        out.append(f"  {len(v['out_of_scope'])} lead(s) outside the change this scan checks: not listed, measured or reviewed.")
    for ld in v["leads"]:
        o = ld["outcome"]
        where = ld.get("read_at") or ld.get("write_at") or ld.get("act_at") or ld.get("entry_point") or ""
        if o.get("finding"):
            m = o.get("measure") or {}
            res = f"{o['state']} ({o.get('reason')})" + (f": {m.get('name')} {m.get('before')} -> {m.get('after')}"
                                                          if m.get("name") and o["state"] != "not_judged" else "")
            if o.get("reproduced"):
                from . import reproduction
                res = reproduction.label(o)
        elif (ld.get("likely") or {}).get("verdict") == "likely":
            res = "likely issue: reviewed, not run" + (" (rare)" if ld["likely"].get("rare") else "") + "; " + "; ".join(
                f"{r.get('role')}: {r.get('reason')}" for r in ld["likely"].get("reviews") or [])
        else:
            res = f"{NOT_MEASURED}" + (f": {o['why']}" if o.get("why") else "") + (
                f" (two reviews: {ld['likely']['verdict'].replace('_', ' ')})" if ld.get("likely") else "")
        out.append(f"  {ld['id']:<4} {ld.get('scenario') if ld.get('scenario') != 'none' else ld.get('vertical')}: {ld.get('title')}"
                   + (f" (also {', '.join(ld['also'])}: the same bug, proved once)" if ld.get("also") else ""))
        out.append(f"       {where}  ->  {res}")
    return out


MCP_TOOLS = [{"name": "hunt",
              "description": "The leads the last hunt proposed (an agent's read of the code: scenario, file:line, why) and what became "
                             "of each: measured by a verifier (its outcome) or proposed, not measured. A lead is never a finding.",
              "inputSchema": {"type": "object", "properties": {"files": {"type": "array", "items": {"type": "string"},
                                                                         "description": "Only leads in these paths."}},
                              "additionalProperties": False},
              "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}}]


def mcp_call(stage, args: dict) -> str:
    v = view(stage.out)
    files = [str(f) for f in (args or {}).get("files") or []]
    if v and files:
        v = {**v, "leads": [ld for ld in v["leads"] if any(str(ld.get(k) or "").startswith(tuple(files))
                                                         for k in ("read_at", "write_at", "act_at", "entry_point"))]}
    return "\n".join(lines(v))
