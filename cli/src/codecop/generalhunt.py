"""The general hunt: a read-only agent pass of its own, apart from the database hunt (hunt.py, whose prompt and lead slots it
never touches), that proposes general code leads: logic errors, outside APIs (retries, idempotency, trusted webhooks,
paging), errors swallowed silently, caches, and blocking calls in async code. Its answer is kept in `<out>/hunt_general.json`
and its leads join `<out>/hunt.json` (ids G1, G2, ...; `pass: general`), so every surface that lists the hunt's leads lists
them. A lead is never a finding: a blocking call in async code is routed to the event-loop and calls kinds' rules (a rule
candidate at the lead's line is tagged; else the miss is logged by library); the others go to the general prover
(generalprove.py) or stay "proposed, not measured".

Settings: keys of their own in `[hunt]` (SETTINGS below), read here, so hunt.py's settings stay as they are. The pass goes
through the run's budget and ledger (queue kind `hunt_general`); a scan that asks nothing never hunts.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import budget

FILE = "hunt_general.json"
PROMPT_VERSION = "hunt-general-5"
SETTINGS = {
    "general": True,                    # every paid scan reads the code for general leads once, in a pass of its own
    "general_tier": "opus",             # a cheaper tier reads too: it missed leads the best tier's proofs and reviews kept
    "general_passes": 1,
    "general_budget_usd": 4.0,          # every general pass together (est. at API rates), within the run budget
    "general_min_usd": 0.6,             # outside the plan's estimate: a smaller pass with what is free, down to this; below, none
    "general_max_leads": 12,            # its own lead slots: the database pass keeps all of [hunt] max_leads
    "general_tool_calls": 60,
    # the general prover (generalprove.py): the function run as it is and fixed in the exec container, stand-ins reviewed
    "general_prove": True,
    "general_prove_tier": "opus",
    "general_review_tier": "opus",      # the stand-in reviewer: a separate call that never sees the measurement
    "general_review": True,             # false: a measured run stays "Measured, not reviewed yet", never proven
    "general_prove_budget_usd": 10.0,   # every prover, repair and review call of the general prover together (est.)
    "general_prove_call_usd": 2.5,      # the most one call may spend
    "general_max_prove_leads": 10,      # leads proved, best first
    "general_prove_plan_leads": 3,      # proofs the plan keeps money for before the general pass has answered
    # the ratings whose leads the general prover takes (worth_doing, negligible, or all); any lead is proved on demand
    "general_prove_matters": "worth_doing",
    "general_prove_attempts": 2,        # the prover's call plus a repair call that gets the lift's or the sandbox's error
    "general_prove_parallel": 3,
    "general_prove_tool_calls": 45,
    "general_review_tool_calls": 30,
    "general_lift_max_lines": 600,      # the most lines lifted for one lead (the exec kinds' lift_max_lines is theirs)
    "general_max_cases": 40,
    "pr_prove_near": False,             # the [hunt] key of hunt.py: read by the general prover too
}
GENERAL = ("logic", "async_blocking", "outside_api", "cache", "swallowed_error")
ROUTES = ("pure_function", "stubbed_io", "existing_rule", "none")
AT = {"type": ["string", "null"], "description": "path:line relative to the repository root"}
SCHEMA = {"type": "object", "properties": {
    "leads": {"type": "array", "items": {"type": "object", "properties": {
        "id": {"type": "string"}, "vertical": {"type": "string", "enum": list(GENERAL)}, "title": {"type": "string"},
        "function_at": AT, "act_at": AT, "entry_point": AT, "more_at": {"type": "array", "items": {"type": "string"}},
        "function": {"type": ["string", "null"]}, "library": {"type": "string"}, "spans_files": {"type": "boolean"},
        "inputs": {"type": ["string", "null"]}, "outside_calls": {"type": "array", "items": {"type": "string"}},
        "expected": {"type": ["string", "null"]}, "actual": {"type": ["string", "null"]},
        "proof_route": {"type": "string", "enum": list(ROUTES)}, "pinned_by_test": AT,
        "why": {"type": "string"}, "trigger": {"type": "string"}, "proof_sketch": {"type": "string"},
        "matters": {"type": "string", "enum": ["worth_doing", "negligible"]},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]}},
        "required": ["id", "vertical", "title", "why", "matters", "confidence"]}},
    "not_read": {"type": "string"}}, "required": ["leads"]}
# Keep the paired observations ephemeral. Only the usual cited leads pass through clean() to the prover.
_COMPARISONS = {"type": "array", "items": {"type": "string"}, "maxItems": 5,
                "description": "Up to five single-line pairs of inputs and predicted outputs, with a file:line for each contract tested by inspection."}
CHANGE_SCHEMA = {**SCHEMA, "properties": {"comparisons": _COMPARISONS, **SCHEMA["properties"]},
                 "required": ["comparisons", *SCHEMA["required"]]}
LOCS = ("function_at", "act_at", "entry_point", "pinned_by_test")

budget.register_queue_kind("hunt_general", step="hunt_general", label="code read for general leads", next_step="ask_agent_to_hunt",
                           items_per_call=1, cost=(0.7, 3.0))


def settings_of(config: dict | None) -> dict:
    """The general keys of `[hunt]` over the defaults, with the hunt's `on` (off: no pass at all)."""
    from . import hunt
    raw = (config or {}).get("hunt") or {}
    h = hunt.settings_of(config)
    out = {**SETTINGS, "on": h["on"], "plan_files": h["plan_files"]}
    for k, v in raw.items():
        if k not in SETTINGS:
            continue
        if k == "general_prove_matters":
            got = [str(x).strip() for x in (v if isinstance(v, list) else str(v).split(",")) if str(x).strip()]
            if not got or set(got) - set(hunt.RATINGS) - {"all"}:
                raise ValueError(f"hunt.{k} must be all or a list of {', '.join(hunt.RATINGS)}.")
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


def load(out_dir: Path) -> dict | None:
    try:
        doc = json.loads((Path(out_dir) / FILE).read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) and isinstance(doc.get("leads"), list) else None


def save(out_dir: Path, doc: dict) -> None:
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    (Path(out_dir) / FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False))


def answered(out_dir: Path) -> bool:
    """A general pass of this commit with this prompt is stored: a re-run never pays again."""
    from . import hunt, huntscope
    doc = load(out_dir)
    return bool(doc) and doc.get("prompt_version") == PROMPT_VERSION and doc.get("commit") == hunt.commit_of(out_dir) \
        and doc.get("source") == "agent" and doc.get("scope_key", "") == huntscope.key(out_dir)


def on(st: dict) -> bool:
    return bool(st.get("on") and st.get("general"))


def queue_items(out_dir: Path, st: dict) -> list[dict]:
    if not on(st) or answered(out_dir):
        return []
    return [budget.item("hunt_general", "hunt_general", label="read the code for general leads", path=True, score=9.5,
                        units=max(int(st["general_passes"]), 1), why="freehand review, past mistakes, logic, outside APIs, swallowed errors, caches, blocking calls")]


def smaller(st: dict, usd: float, per_pass: tuple | None = None) -> dict:
    """The settings of a smaller pass that fits `usd`: its cap, and tool calls and leads in proportion to what a pass
    costs (the middle of the estimator's range for one pass, else the cap)."""
    mid = (float(per_pass[0]) + float(per_pass[1])) / 2 if per_pass else float(st["general_budget_usd"])
    share = max(min(usd / max(mid, 0.01), 1.0), 0.0)
    return {**st, "general_budget_usd": round(usd, 2), "general_passes": 1,
            "general_tool_calls": max(int(int(st["general_tool_calls"]) * share), 10),
            "general_max_leads": max(int(int(st["general_max_leads"]) * share), 3)}


def prompt(st: dict, *, change: bool = False) -> str:
    from .rank import load_prompt
    rules, change_review, whole_review, fields = load_prompt("hunt_general").split("<!-- section -->")
    text = rules + (change_review if change else whole_review) + fields
    return text.replace("{tool_calls}", str(int(st["general_tool_calls"]))) \
        .replace("{max_leads}", str(int(st["general_max_leads"])))


def clean(output: dict, root: Path, cap: int) -> tuple[list[dict], int]:
    """The agent's general leads with every location checked (heat.cited); a lead left with no location is dropped."""
    from .heat import cited
    keys = SCHEMA["properties"]["leads"]["items"]["properties"]
    out, dropped = [], 0
    for raw in (output or {}).get("leads") or []:
        if not isinstance(raw, dict) or not raw.get("title") or raw.get("vertical") not in GENERAL:
            dropped += 1
            continue
        lead = {k: raw.get(k) for k in keys if raw.get(k) not in (None, "", [])}
        for k in LOCS:
            if k in lead:
                got = cited(root, lead[k])
                if got:
                    lead[k] = got
                else:
                    lead.setdefault("uncited", []).append(str(lead.pop(k))[:200])
        if "more_at" in lead:
            lead["more_at"] = [c for c in (cited(root, x) for x in lead["more_at"] if isinstance(x, str)) if c]
        if not any(lead.get(k) for k in ("function_at", "act_at", "entry_point", "more_at")):
            dropped += 1
            continue
        lead.update(scenario="none", **{"pass": "general"})
        out.append(lead)
        if len(out) >= cap:
            break
    return out, dropped


def merge(passes: list[list[dict]], window: int) -> list[dict]:
    """Keep separate defects at one site. Like checklist.twins, require a matching description as well as proximity."""
    from .hunt import _split

    def site(lead):
        return _split(lead.get("act_at") or lead.get("function_at") or lead.get("entry_point") or "")

    out: list[dict] = []
    for n, leads in enumerate(passes, 1):
        for ld in leads:
            f, a = site(ld)
            same = next((k for k in out if f and site(k)[0] == f and abs(site(k)[1] - a) <= window
                         and (k.get("title") == ld.get("title") or _overlap(k, ld) >= SAME_WORDS)), None)
            if same is not None:
                same["passes"] = sorted(set(same.get("passes") or []) | {n})
                continue
            out.append({**ld, "passes": [n]})
    for i, ld in enumerate(out, 1):
        ld["id"] = f"G{i}"
    return out


def ask(root: Path, out_dir: Path, runner, st: dict, log=None, files=None) -> dict:
    """The general passes (through the runner given: the run's BudgetRunner in a scan), all within general_budget_usd;
    writes hunt_general.json and joins the leads to hunt.json. A pass that fails after an earlier one keeps what was answered.
    `files`: one reading pass after the planned ones over these files (readmore.py); its leads are added to the stored ones."""
    from . import history, hunt, huntplan, huntscope, proofdeps
    say = log or (lambda t: None)
    if files is not None:
        st = {**st, "general_passes": 1}
    cap = float(st["general_budget_usd"]) or None
    got, spent, dropped, models, turns, not_read, reads = [], 0.0, 0, [], 0, "", []
    scope = huntscope.load(out_dir)
    targets = list(scope.get("places") or {}) if scope is not None else None
    if files is not None:
        targets = [p for p in files if targets is None or p in targets]
    cases = history.regression_cases(Path(root), out_dir, targets, places=scope["places"] if scope else None)
    if cases:
        say(f"Freehand review · {len(cases)} regression scenarios from past fixes")
    change = scope is not None and scope.get("mode") != "path"
    review = prompt(st, change=change) + history.regression_prompt(cases)
    from . import scenario_memory, verification
    review += verification.knowledge(Path(root), out_dir, targets or [])
    review += scenario_memory.lessons(Path(root), targets)
    review += verification.context(verification.prepare(Path(root)), next(iter(targets or []), ""))
    review += ("\nFor stateful changes, trace one short sequence of real operations from a valid initial state. "
               "Compare the final observable state with a nearby control and cite the contract. "
               "For mutable collections, compare public views after a write, including inherited operators "
               "and writes during an in-progress read. Check which operations the contract supports. "
               "For event-driven code, compare equivalent state transitions via different paths. Check "
               "which observers were already subscribed at each transition, including inside callbacks. "
               "Keep findings in scope and concrete.\n")
    schema = CHANGE_SCHEMA if change else SCHEMA
    scope_prompt = huntscope.prompt(out_dir)
    plan_meta: dict = {}
    for n in range(max(int(st["general_passes"]), 1)):
        left = None if cap is None else round(cap - spent, 4)
        if left is not None and left <= 0:
            say(f"general hunt: pass {n + 1} not asked ([hunt] general_budget_usd ${cap:.2f} spent)")
            break
        if hasattr(runner, "tell"):
            runner.tell("hunt_general", 1)
        plan_text, meta = huntplan.for_pass(out_dir, "general", int(st.get("plan_files") or 0),
                                            also_read={proofdeps._rel(Path(root), str(p)) for p in reads}, files=files)
        plan_meta = plan_meta or meta
        try:
            result = runner.run(review + plan_text + scope_prompt, schema, Path(root), model=st["general_tier"] or None,
                                max_budget_usd=left)
        except Exception:
            if not got:
                raise
            say(f"general hunt: pass {n + 1} stopped; the leads of the passes before it are kept")
            break
        leads, d = clean(getattr(result, "output", None) or {}, Path(root), int(st["general_max_leads"]))
        got.append(leads)
        dropped += d
        spent += float(getattr(result, "cost_usd", 0) or 0)
        models.append(getattr(result, "model", ""))
        turns += int(getattr(result, "turns", 0) or 0)
        not_read = not_read or str(((getattr(result, "output", None) or {}).get("not_read")) or "")[:400]
        reads += list(getattr(result, "reads", None) or [])
    leads = merge(got, int(hunt.SETTINGS["site_window"]))
    if files is not None and answered(out_dir):
        doc = add_pass(load(out_dir), leads, "G", spent, models, turns, dropped, proofdeps.read_files(Path(root), reads), out_dir)
        save(out_dir, doc)
        attach(out_dir)
        say(f"general hunt: {doc['more'][-1]['leads']} new lead(s) from a pass over {len(files)} unread file(s), est. ${spent:.2f}")
        return doc
    doc = {"schema_version": 1, "generated_at": hunt.now(), "source": "agent", "prompt_version": PROMPT_VERSION, "regression_cases": len(cases),
           "commit": hunt.commit_of(out_dir), "model": ", ".join(dict.fromkeys(m for m in models if m)), "passes": len(got),
           "scope_key": huntscope.key(out_dir), "cost_usd": round(spent, 4), "turns": turns, "dropped_uncited": dropped, "not_read": not_read, "leads": leads,
           "read_files": proofdeps.read_files(Path(root), reads), **({"plan": plan_meta} if plan_meta else {})}
    save(out_dir, doc)
    attach(out_dir, fresh=True)
    say(f"general hunt: {len(leads)} lead(s) from {len(got)} pass(es), {dropped} dropped (no cited line exists), est. ${spent:.2f}")
    return doc


def add_pass(doc: dict, new: list[dict], prefix: str, spent: float, models: list, turns: int, dropped: int, read: list,
             out_dir: Path) -> dict:
    """A stored general or checklist pass with one more reading pass (readmore.py) added: its leads not at the site of a
    lead already in hunt.json on the same bug (checklist.clean's rule) numbered after the stored ones; reads, spend and
    passes added up; the stored plan's meta kept. `more` lists each added pass."""
    from . import checklist, hunt
    window = int(hunt.SETTINGS["site_window"])
    others = list((hunt.load(out_dir) or {}).get("leads") or []) + list(doc.get("leads") or [])
    kept = checklist.twins(new, others, window, 0)
    n = max([int(str(ld.get("id") or "")[1:]) for ld in doc.get("leads") or [] if str(ld.get("id") or "")[1:].isdigit()] or [0])
    passes = int(doc.get("passes") or 1) + 1
    for i, ld in enumerate(kept[0], n + 1):
        ld["id"], ld["passes"] = f"{prefix}{i}", [passes]
    out = {**doc, "leads": list(doc.get("leads") or []) + kept[0], "passes": passes,
           "cost_usd": round(float(doc.get("cost_usd") or 0) + spent, 4), "turns": int(doc.get("turns") or 0) + turns,
           "dropped_uncited": int(doc.get("dropped_uncited") or 0) + dropped,
           "read_files": sorted(set(doc.get("read_files") or []) | set(read or [])),
           "model": ", ".join(dict.fromkeys(m for m in [*str(doc.get("model") or "").split(", "), *models] if m))}
    out["more"] = list(doc.get("more") or []) + [{"pass": passes, "cost_usd": round(spent, 4), "leads": len(kept[0]),
                                                  "repeats": len(kept[1]), "read": len(set(read or []) - set(doc.get("read_files") or []))}]
    return out


def from_file(root: Path, out_dir: Path, path: Path) -> dict:
    """General leads from a file (the agent's output shape) instead of asking: checked the same way, no spend."""
    from . import hunt
    raw = json.loads(Path(path).read_text())
    leads, dropped = clean(raw if isinstance(raw, dict) else {"leads": raw}, Path(root), 10_000)
    doc = {"schema_version": 1, "generated_at": hunt.now(), "source": "file", "prompt_version": PROMPT_VERSION,
           "commit": hunt.commit_of(out_dir), "model": "", "cost_usd": 0.0, "dropped_uncited": dropped,
           "leads": merge([leads], int(hunt.SETTINGS["site_window"]))}
    save(out_dir, doc)
    attach(out_dir, fresh=True)
    return doc


def attach(out_dir: Path, fresh: bool = False) -> int:
    """The stored general leads into hunt.json (after the database pass rewrote it, or after a new general pass when
    `fresh`): a general lead already there keeps what became of it (taken, proof). Returns the leads attached."""
    from . import checklist, hunt
    g = load(out_dir)
    from .finders import ask as finder_ask
    extra = checklist.leads(out_dir) + finder_ask.leads(out_dir)    # the checklist's (K1, ...) and the finders' (F1, ...) too
    if not g and not extra:
        return 0
    g = {**(g or {}), "leads": list((g or {}).get("leads") or []) + extra}
    doc = hunt.load(out_dir) or {"schema_version": 1, "generated_at": g.get("generated_at"), "source": "general", "prompt_version": "",
                                 "commit": g.get("commit"), "model": "", "cost_usd": 0.0, "leads": []}
    have = {ld.get("id"): ld for ld in doc["leads"] if ld.get("pass") == "general"}
    # a general-vertical lead with no pass came from a leads file read by the database pass: it is the general pass's
    kept = [ld for ld in doc["leads"] if ld.get("pass") != "general" and ld.get("vertical") not in GENERAL]
    for ld in g["leads"]:
        old = have.get(ld["id"])
        same = old is not None and not fresh and all(old.get(k) == ld.get(k) for k in ("title", "function_at", "act_at"))
        kept.append(old if same else dict(ld))
    doc["leads"] = kept
    doc["general"] = {k: g.get(k) for k in ("generated_at", "source", "model", "passes", "cost_usd", "prompt_version", "not_read")}
    same_bug(doc["leads"], int(hunt.SETTINGS["site_window"]))
    hunt.save(out_dir, doc)
    return len(g["leads"])


def _cites(ld: dict, keys: tuple) -> list[tuple[str, int]]:
    from .hunt import _split
    out = [_split(str(ld.get(k) or "")) for k in keys] + [_split(str(x)) for x in ld.get("more_at") or []]
    return [(f, n) for f, n in out if f and n]


SAME_WORDS = 0.5    # same_bug: the share of the shorter lead's words (title and why) the other lead also uses
_SKIP = {"that", "with", "when", "then", "this", "from", "into", "have", "never", "every", "both", "their", "there", "which", "after",
         "before", "does", "only", "same", "they", "while", "would", "could"}


def _words(ld: dict) -> set[str]:
    text = f"{ld.get('title') or ''} {ld.get('why') or ''}".lower()
    return {w for w in re.findall(r"[a-z_][a-z0-9_]+", text) if len(w) >= 4 and w not in _SKIP}


def _overlap(a: dict, b: dict) -> float:
    wa, wb = _words(a), _words(b)
    return len(wa & wb) / max(min(len(wa), len(wb)), 1)


def same_bug(leads: list[dict], window: int) -> None:
    """The two passes' leads on one bug, marked so it is proved once and shown once: a general lead whose act line (else
    its function line) is within `window` lines of a database lead's cited line, two or more of their cited lines meeting
    (entry points aside: one route serves many bugs), and at least SAME_WORDS of the shorter one's words (title and why) in
    the other (one handler holds several bugs at the same lines). The database lead is kept (its replica measures the real
    database), unless a replica cannot settle its kind (prover.NOT_PROVED) or the general prover cannot run the other
    (its own NOT_PROVED, no proof route): the one not kept gets `same_as` = the kept one's id."""
    from .generalnode import lang_of
    from .generalprove import NOT_PROVED as G_NOT
    from .hunt import _split
    from .prover import NOT_PROVED as DB_NOT
    for ld in leads:
        ld.pop("same_as", None)
    near = lambda a, b: a[0] == b[0] and abs(a[1] - b[1]) <= window  # noqa: E731
    db = [ld for ld in leads if ld.get("pass") != "general"]
    for g in (ld for ld in leads if ld.get("pass") == "general"):
        act = _split(str(g.get("act_at") or g.get("function_at") or ""))
        gc = _cites(g, ("act_at", "function_at"))
        for h in db:
            if h.get("same_as"):
                continue
            hc = _cites(h, ("read_at", "write_at", "act_at"))
            if not act[0] or not any(near(act, c) for c in hc) or sum(any(near(c, x) for x in gc) for c in hc) < 2:
                continue
            if _overlap(g, h) < SAME_WORDS:     # the same sites, another bug (one handler holds several): both stay
                continue
            runs_g = g.get("vertical") not in G_NOT and g.get("proof_route") != "none" and bool(lang_of(act[0]))
            keep_g = h.get("vertical") in DB_NOT and runs_g
            (h if keep_g else g)["same_as"] = (g if keep_g else h)["id"]
            break


def for_upload(out_dir: Path) -> dict | None:
    """The hunt's upload (hunt.for_upload) with the general pass's spend counted in."""
    from . import checklist, hunt
    up = hunt.for_upload(out_dir)
    g = (hunt.load(out_dir) or {}).get("general") or {}
    ck = checklist.load(out_dir) or {}
    if up and (g or ck):
        up["cost_usd"] = round(float(up.get("cost_usd") or 0) + float(g.get("cost_usd") or 0) + float(ck.get("cost_usd") or 0), 4)
        up["general"] = {k: g.get(k) for k in ("model", "cost_usd", "source")}
    return up


# --- blocking calls in async code: routed to the event-loop and calls kinds' rules -------------------------------------

def candidates(k, ctx, cands: list[dict]) -> list[dict]:
    """The `loop` and `calls` kinds' candidates with each async_blocking lead's rule site tagged (`hunt`: the lead's id, so
    it is measured as the rule measures it); a lead with no rule site within the site window is logged as a miss (library and
    shape) in hunt_general.json `misses`, the input of the miss-to-rule loop. Never raises."""
    from . import hunt
    try:
        doc = hunt.load(ctx.out_dir)
        leads = [ld for ld in (doc or {}).get("leads") or [] if ld.get("pass") == "general" and ld.get("vertical") == "async_blocking"]
        if not leads:
            return cands
        window = int(hunt.SETTINGS["site_window"])
        for ld in leads:
            f, line = hunt._split(ld.get("act_at") or "")
            rule = next((c for c in cands if f and c.get("file") == f and abs(int(c.get("line") or 0) - line) <= window
                         and (k.name != "calls" or c.get("scenario") == "blocking_in_async")), None)
            if rule is not None:
                rule.setdefault("hunt", ld["id"])
                ld["taken"] = {"kind": k.name, "candidate": rule["id"], "scenario": rule.get("scenario") or "", "from": "rule"}
                ld.pop("not_taken", None)
            elif not (ld.get("taken") or {}).get("kind"):
                ld["not_taken"] = "a blocking call no event-loop or calls rule found at this line (logged for the rules)"
        hunt.save(ctx.out_dir, doc)
        g = load(ctx.out_dir)
        if g is not None:       # the leads no rule took, by library and shape: what a rule widening reads
            g["misses"] = [{"lead": ld["id"], "at": ld.get("act_at") or ld.get("function_at") or "", "library": ld.get("library") or "",
                            "title": str(ld.get("title") or "")[:160]} for ld in leads if not (ld.get("taken") or {}).get("kind")]
            save(ctx.out_dir, g)
    except Exception as e:      # noqa: BLE001 -- a lead must never lose the rules' candidates
        ctx.say(f"general hunt: leads not tagged ({type(e).__name__}: {e})")
    return cands
