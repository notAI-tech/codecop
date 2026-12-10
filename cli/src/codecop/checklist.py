"""The checklist pass: one read-only agent call after the general hunt that goes through bug classes a general read tends
to skip (money units and currency, silent row caps and pagination, plan / trial / tenant gates, dedupe keys that merge
real rows, text and encoding crashes, error paths that lose an outcome, caps one path bypasses, holds anyone can take,
absolute writes over increments, zero values over defaults, replayed rejections, revoked credentials still accepted,
queries a list page runs per row: CHECKS). It is told the leads already reported, so it
adds rather than repeats. Its leads (K1, K2, ...) are general leads (`pass: general`, `check`: the class): they join
hunt.json through generalhunt.attach, the general prover takes them where it has a route, and the likely tier
(likely.py) reviews the rest. Kept in `<out>/hunt_checklist.json`.

Settings: `checklist_*` keys of `[hunt]` (SETTINGS). Spending: the run's budget and ledger (queue kind `hunt_checklist`).
"""

from __future__ import annotations

import json
from pathlib import Path

from . import budget

FILE = "hunt_checklist.json"
PROMPT_VERSION = "hunt-checklist-4"     # 4: repeated reads (timers, refill loops, per-item helpers, rebuilt lists, search per term)
SETTINGS = {
    "checklist": True,              # every paid scan runs the checklist pass once per commit, after the general pass
    "checklist_tier": "opus",
    "checklist_budget_usd": 2.5,
    "checklist_min_usd": 0.6,       # a smaller pass (fewer tool calls) down to this much, before none; below it, skipped and said
    "checklist_max_leads": 10,
    "checklist_tool_calls": 45,
}
CHECKS = ("money_units", "row_cap", "plan_gate", "dedupe_key", "encoding", "lost_outcome", "event_without_save", "cap_bypass",
          "unbounded_hold", "absolute_write", "zero_over_default", "replayed_rejection", "revoked_access", "per_row_display",
          "repeated_reads")
VERTICAL = {"lost_outcome": "swallowed_error", "repeated_reads": "cache"}      # every other class is a logic lead to the general prover

budget.register_queue_kind("hunt_checklist", step="hunt_checklist", label="code read with the bug-class checklist",
                           next_step="ask_agent_to_hunt", items_per_call=1, cost=(0.4, 2.0))


def settings_of(config: dict | None) -> dict:
    from . import hunt
    raw = (config or {}).get("hunt") or {}
    h = hunt.settings_of(config)
    out = {**SETTINGS, "on": h["on"], "plan_files": h["plan_files"]}
    for k, v in raw.items():
        if k not in SETTINGS:
            continue
        if isinstance(SETTINGS[k], bool):
            out[k] = bool(v)
        elif isinstance(SETTINGS[k], (int, float)):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
                raise ValueError(f"hunt.{k} must be a number of zero or more.")
            out[k] = type(SETTINGS[k])(v)
        else:
            out[k] = str(v)
    return out


def on(st: dict) -> bool:
    return bool(st.get("on") and st.get("checklist"))


def schema() -> dict:
    from .generalhunt import SCHEMA as G
    item = json.loads(json.dumps(G["properties"]["leads"]["items"]))
    item["properties"].pop("vertical", None)
    item["properties"]["check"] = {"type": "string", "enum": list(CHECKS)}
    item["properties"]["proof_route"]["enum"] = ["pure_function", "stubbed_io", "none"]
    item["required"] = ["id", "check", "title", "why", "matters", "confidence"]
    return {"type": "object", "properties": {"leads": {"type": "array", "items": item}, "not_read": {"type": "string"}},
            "required": ["leads"]}


def load(out_dir: Path) -> dict | None:
    try:
        doc = json.loads((Path(out_dir) / FILE).read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) and isinstance(doc.get("leads"), list) else None


def leads(out_dir: Path) -> list[dict]:
    return list((load(out_dir) or {}).get("leads") or [])


def answered(out_dir: Path) -> bool:
    from . import hunt, huntscope
    doc = load(out_dir)
    return bool(doc) and doc.get("prompt_version") == PROMPT_VERSION and doc.get("commit") == hunt.commit_of(out_dir) \
        and doc.get("source") == "agent" and doc.get("scope_key", "") == huntscope.key(out_dir)


def skipped(out_dir: Path, why: str) -> None:
    """The pass was not asked (`why`: budget): kept so the coverage and the report say so; asked again next scan."""
    from . import hunt
    if answered(out_dir):
        return
    doc = {"schema_version": 1, "generated_at": hunt.now(), "source": "skipped", "skipped": why, "leads": [],
           "commit": hunt.commit_of(out_dir)}
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    (Path(out_dir) / FILE).write_text(json.dumps(doc, indent=1))


def smaller(st: dict, usd: float, per_pass: tuple | None = None) -> dict:
    """The settings of a smaller pass that fits `usd`: its cap, and tool calls and leads in proportion to what a pass
    costs (the middle of the estimator's range for one pass, else the cap: the cap is a ceiling, not a pass's cost)."""
    mid = (float(per_pass[0]) + float(per_pass[1])) / 2 if per_pass else float(st["checklist_budget_usd"])
    share = max(min(usd / max(mid, 0.01), 1.0), 0.0)
    return {**st, "checklist_budget_usd": round(usd, 2), "checklist_tool_calls": max(int(st["checklist_tool_calls"] * share), 10),
            "checklist_max_leads": max(int(st["checklist_max_leads"] * share), 3)}


def queue_items(out_dir: Path, st: dict) -> list[dict]:
    if not on(st) or answered(out_dir):
        return []
    it = budget.item("hunt_checklist", "hunt_checklist", label="read the code with the bug-class checklist", path=True, score=9.4,
                     why="money units, row caps, plan gates, dedupe keys, encoding, lost outcomes")
    return [{**it, "shrink_low_usd": float(st["checklist_min_usd"])}]


def already(out_dir: Path) -> str:
    """The leads of the other passes as the prompt lists them: id, location, title."""
    from . import hunt
    rows = []
    for ld in (hunt.load(out_dir) or {}).get("leads") or []:
        if str(ld.get("id") or "").startswith("K"):
            continue
        at = ld.get("act_at") or ld.get("read_at") or ld.get("write_at") or ld.get("function_at") or ""
        rows.append(f"- {ld.get('id')} {at}: {str(ld.get('title') or '')[:160]}")
    return "\n".join(rows) or "(none)"


def prompt(st: dict, out_dir: Path) -> str:
    from .huntscope import prompt as scope
    from .rank import load_prompt
    return load_prompt("hunt_checklist").replace("{tool_calls}", str(int(st["checklist_tool_calls"]))) \
        .replace("{max_leads}", str(int(st["checklist_max_leads"]))).replace("{already}", already(out_dir)) + scope(out_dir)


def clean(output: dict, root: Path, cap: int, others: list[dict]) -> tuple[list[dict], int, list[dict]]:
    """The checklist's leads as general leads (ids K1, ...), each location checked; a lead at the sites of an earlier
    pass's lead on the same bug (generalhunt._overlap) is a repeat, kept apart."""
    from . import generalhunt, hunt
    got, dropped = [], 0
    for src in (output or {}).get("leads") or []:
        if not isinstance(src, dict) or src.get("check") not in CHECKS:
            dropped += 1
            continue
        one, d = generalhunt.clean({"leads": [{**src, "vertical": VERTICAL.get(src["check"], "logic")}]}, Path(root), 1)
        dropped += d
        got += [{**ld, "check": src["check"]} for ld in one]
    out, repeats = twins(got, others, int(hunt.SETTINGS["site_window"]), cap)
    for i, ld in enumerate(out, 1):
        ld["id"] = f"K{i}"
        ld["passes"] = [1]
    return out, dropped, repeats


def twins(got: list[dict], others: list[dict], window: int, cap: int) -> tuple[list[dict], list[dict]]:
    """(leads kept, repeats): a lead at the sites of another lead on the same bug (generalhunt._overlap) is a repeat."""
    from . import generalhunt, hunt
    out, repeats = [], []
    for ld in got:
        if cap and len(out) >= cap:
            break
        a = hunt._split(ld.get("act_at") or ld.get("function_at") or "")
        twin = next((o for o in others if a[0] and any(
            hunt._split(str(o.get(k) or ""))[0] == a[0] and abs(hunt._split(str(o.get(k) or ""))[1] - a[1]) <= window
            for k in ("act_at", "function_at", "read_at", "write_at")) and generalhunt._overlap(ld, o) >= generalhunt.SAME_WORDS), None)
        if twin is not None:
            repeats.append({"title": ld.get("title"), "at": ld.get("act_at") or ld.get("function_at"), "same_as": twin.get("id")})
            continue
        out.append(ld)
    return out, repeats


def ask(root: Path, out_dir: Path, runner, st: dict, log=None, files=None) -> dict:
    """The checklist call through the runner given (the run's BudgetRunner in a scan); writes hunt_checklist.json and
    joins its leads to hunt.json."""
    from . import generalhunt, hunt, huntscope, proofdeps
    say = log or (lambda t: None)
    if hasattr(runner, "tell"):
        runner.tell("hunt_checklist", 1)
    from . import huntplan
    plan_text, plan_meta = huntplan.for_pass(out_dir, "checklist", int(st.get("plan_files") or 0), files=files)
    result = runner.run(prompt(st, out_dir) + plan_text, schema(), Path(root), model=st["checklist_tier"] or None,
                        max_budget_usd=float(st["checklist_budget_usd"]) or None)
    output = getattr(result, "output", None) or {}
    others = [ld for ld in (hunt.load(out_dir) or {}).get("leads") or [] if not str(ld.get("id") or "").startswith("K")]
    if files is not None and answered(out_dir):     # a reading pass after the planned ones (readmore.py): added to the stored one
        others += leads(out_dir)
        found, dropped, repeats = clean(output, Path(root), int(st["checklist_max_leads"]), others)
        doc = generalhunt.add_pass(load(out_dir), found, "K", float(getattr(result, "cost_usd", 0) or 0), [getattr(result, "model", "")],
                                   int(getattr(result, "turns", 0) or 0), dropped,
                                   proofdeps.read_files(Path(root), getattr(result, "reads", None)), out_dir)
        (Path(out_dir) / FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False))
        generalhunt.attach(out_dir)
        say(f"checklist: {doc['more'][-1]['leads']} new lead(s) from a pass over {len(files)} unread file(s), est. "
            f"${float(getattr(result, 'cost_usd', 0) or 0):.2f}")
        return doc
    found, dropped, repeats = clean(output, Path(root), int(st["checklist_max_leads"]), others)
    doc = {"schema_version": 1, "generated_at": hunt.now(), "source": "agent", "prompt_version": PROMPT_VERSION,
           "commit": hunt.commit_of(out_dir), "model": getattr(result, "model", "") or "", "cost_usd": round(float(getattr(result, "cost_usd", 0) or 0), 4),
           "scope_key": huntscope.key(out_dir), "turns": int(getattr(result, "turns", 0) or 0), "dropped_uncited": dropped, "repeats": repeats,
           "not_read": str(output.get("not_read") or "")[:400], "leads": found,
           "read_files": proofdeps.read_files(Path(root), getattr(result, "reads", None)), **({"plan": plan_meta} if plan_meta else {})}
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    (Path(out_dir) / FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False))
    generalhunt.attach(out_dir, fresh=True)
    say(f"checklist: {len(found)} lead(s), {len(repeats)} repeat(s) of earlier leads, {dropped} dropped (no cited line exists), "
        f"est. ${doc['cost_usd']:.2f}")
    return doc
