"""The question stage: one narrow question per place a finder listed (finders/questions.py), asked of the best tier in
batches of places of one class, the answer stored per place.

Stored answers: `<out>/finder_answers.json`, keyed by (class, place fingerprint, question version). A later scan, or a pull
request check, asks only the places whose key has no answer: a place whose function did not change keeps its answer,
nothing is paid twice. Coverage per class: places listed, asked (answered now or before), raised, not asked (and why).

A raised place becomes a general lead (ids F1, F2, ...; `pass: general`; `check`: its class) joined to hunt.json by
generalhunt.attach, so it goes the general leads' way: the general prover where it has a route, the likely tier's two
reviews otherwise. The free reading passes stay; this stage covers the classes it lists.

Settings: `[finders]` (SETTINGS). Spending: the run's budget and ledger (queue kind `finder_ask`, one unit per batch).

Fast tier first (`fast_first`, default on, only when `tier` is the best tier): every batch is asked of the provider's
fast tier first, and its answer at a place is kept only when `fast_kept` says so: it raises the place (the lead still
goes to the best tier's proof or two reviews), or it does not raise it, is sure (`high`) and cites a line that exists.
Every other place is asked again of the best tier, nothing of the fast answer reused. The fast tier's sure "no" is what
the rule trusts; its unsure "no" is where it missed most of what the best tier raised.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from .. import budget

FILE = "finder_answers.json"
PROMPT_VERSION = "finder-question-1"
SETTINGS = {
    "on": True,                 # every paid scan lists the places (free) and asks the questions within its budget
    "tier": "opus",
    "fast_first": True,         # the fast tier answers first; kept only by fast_kept, the rest asked of `tier` (above)
    "batch_places": 8,          # places of one class asked in one call
    "call_usd": 1.5,            # the most one call may spend (est. at API rates)
    "budget_usd": 8.0,          # every question of one scan together
    "min_usd": 0.3,             # below this left, no further call
    "tool_calls_per_place": 4,
    "max_places": 200,          # most places asked in one scan, by class order; the rest are listed as not asked
    "classes": "",              # comma list to ask only these classes ("" = all)
    "parallel": 3,              # batches asked at the same time
}
SCHEMA = {"type": "object", "properties": {"answers": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "string"}, "raise": {"type": "boolean"}, "scenario": {"type": "string"},
    "evidence": {"type": "array", "items": {"type": "string"}},
    "sure": {"type": "string", "enum": ["high", "medium", "low"]},
    "matters": {"type": "string", "enum": ["worth_doing", "negligible"]},
    "proof_route": {"type": "string", "enum": ["pure_function", "stubbed_io", "none"]}},
    "required": ["id", "raise", "scenario", "sure"]}}}, "required": ["answers"]}

budget.register_queue_kind("finder_ask", step="finder_ask", label="questions at the places a finder listed",
                           next_step="ask_agent_to_hunt", items_per_call=1, cost=(0.03, 0.10))


def settings_of(config: dict | None) -> dict:
    raw = (config or {}).get("finders") or {}
    out = dict(SETTINGS)
    for k, v in raw.items():
        if k not in SETTINGS:
            continue
        if isinstance(SETTINGS[k], bool):
            out[k] = bool(v)
        elif isinstance(SETTINGS[k], (int, float)):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
                raise ValueError(f"finders.{k} must be a number of zero or more.")
            out[k] = type(SETTINGS[k])(v)
        else:
            out[k] = str(v)
    return out


def key(p: dict) -> str:
    """The stored answer's key: class, place fingerprint, question version."""
    from .questions import CLASSES
    return f"{p['class']}|{p['fp']}|v{CLASSES[p['class']]['version']}"


def load(out_dir: Path) -> dict:
    try:
        doc = json.loads((Path(out_dir) / FILE).read_text())
    except (OSError, ValueError):
        doc = {}
    if not isinstance(doc, dict) or not isinstance(doc.get("answers"), dict):
        doc = {"schema_version": 1, "answers": {}}
    return doc


def save(out_dir: Path, doc: dict) -> None:
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    (Path(out_dir) / FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False))


def _chosen(places: list[dict], st: dict) -> list[dict]:
    want = {c.strip() for c in str(st.get("classes") or "").split(",") if c.strip()}
    return [p for p in places if not want or p["class"] in want]


def out_of_scope(out_dir: Path, places: list[dict]) -> dict:
    """key -> why a place is outside this scan's scope: a pull request (huntscope's scope) asks only places whose function
    holds changed lines (`pr_scope`); a scan limited to areas (sizeplan's area scope) only places in its areas' files
    (`area_scope`). A whole-repository scan: {}."""
    from .. import huntscope, sizeplan
    out = {}
    hs = huntscope.load(out_dir)
    if hs is not None:
        core = {"places": {f: [p for p in ps if p[2] in huntscope.CORE] for f, ps in (hs.get("places") or {}).items()}}
        for p in places:
            if not huntscope.inside({"function_at": f"{p['path']}:{p['line']}"}, core):
                out[key(p)] = "pr_scope"
    sc = sizeplan.scope(out_dir)
    if sc is not None:
        files = set(sc.get("files") or [])
        for p in places:
            if p["path"] not in files:
                out.setdefault(key(p), "area_scope")
    return out


def todo(out_dir: Path, places: list[dict], st: dict) -> list[dict]:
    """The places in scope with no stored answer for their key, in class order (questions.CLASSES), at most max_places."""
    from .questions import CLASSES
    have = load(out_dir)["answers"]
    order = {c: i for i, c in enumerate(CLASSES)}
    outside = out_of_scope(out_dir, places)
    left = [p for p in _chosen(places, st) if key(p) not in have and key(p) not in outside]
    left.sort(key=lambda p: (order.get(p["class"], 99), p["path"], p["line"]))
    return left[:int(st["max_places"])] if st.get("max_places") else left


def batches(places: list[dict], size: int) -> list[list[dict]]:
    """Places of one class, neighbours together (sorted by path), `size` at most per batch."""
    out, by = [], {}
    for p in places:
        by.setdefault(p["class"], []).append(p)
    for cls, ps in by.items():
        for i in range(0, len(ps), max(int(size), 1)):
            out.append(ps[i:i + max(int(size), 1)])
    return out


def queue_items(out_dir: Path, places: list[dict], st: dict, file_area: dict | None = None) -> list[dict]:
    """One item per area of the size plan (`file_area`: file -> area n; `area` on the item, sizeplan.item_area), its
    units the batches of its places in scope; places in no area are one item of their own (the size plan's rest)."""
    if not st.get("on"):
        return []
    groups: dict = {}
    for p in todo(out_dir, places, st):
        groups.setdefault((file_area or {}).get(p["path"]), []).append(p)
    out = []
    for area, ps in sorted(groups.items(), key=lambda x: (x[0] is None, x[0] if isinstance(x[0], int) else 0)):
        n = len(batches(ps, int(st["batch_places"])))
        it = budget.item("finder_ask", "finder_ask" + (f":{area}" if area is not None else ""), path=True, score=9.3, units=n,
                         label="ask the narrow question at each place a finder listed", why="one question per risky place of a known bug class")
        # a full scan's plan keeps at least the stage's smallest ask for the first item (budget.plan: fewer batches)
        out.append({**it, **({"area": area} if area is not None else {}), **({} if out else {"shrink_low_usd": float(st["min_usd"])})})
    return out


def prompt(batch: list[dict], st: dict) -> str:
    from ..rank import load_prompt
    from .questions import CLASSES
    q = CLASSES[batch[0]["class"]]
    rows = []
    for i, p in enumerate(batch, 1):
        facts = "".join(f"\n  - {x}" for x in p.get("facts") or [])
        rows.append(f"- P{i}: `{p['path']}:{p['line']}`" + (f" in `{p['function']}`" if p.get("function") else "") +
                    f"\n  code: `{p['anchor'][:180]}`{facts}")
    calls = int(st["tool_calls_per_place"]) * len(batch) + 4
    return load_prompt("finder_question").replace("{tool_calls}", str(calls)).replace("{label}", q["label"]) \
        .replace("{ask}", q["ask"]).replace("{real}", q["real"]).replace("{not_real}", q["not_real"]).replace("{places}", "\n".join(rows))


def _clean(root: Path, batch: list[dict], output: dict, model: str, cost: float) -> dict:
    from ..heat import cited
    got = {}
    for a in (output or {}).get("answers") or []:
        if not isinstance(a, dict):
            continue
        try:
            i = int(str(a.get("id") or "").lstrip("Pp")) - 1
        except ValueError:
            continue
        if not 0 <= i < len(batch):
            continue
        p = batch[i]
        ev = [c for c in (cited(root, x) for x in a.get("evidence") or [] if isinstance(x, str)) if c]
        got[key(p)] = {"class": p["class"], "path": p["path"], "line": p["line"], "function": p.get("function") or "",
                       "raise": bool(a.get("raise")), "scenario": str(a.get("scenario") or "")[:600], "evidence": ev[:8],
                       "sure": a.get("sure") if a.get("sure") in ("high", "medium", "low") else "low",
                       "matters": a.get("matters") if a.get("matters") in ("worth_doing", "negligible") else "negligible",
                       "proof_route": a.get("proof_route") if a.get("proof_route") in ("pure_function", "stubbed_io", "none") else "none",
                       "model": model, "cost_usd": round(cost / max(len(batch), 1), 4), "asked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                       "prompt_version": PROMPT_VERSION}
    return got


def fast_kept(a: dict) -> bool:
    """A fast-tier answer is kept when it raises the place (the lead still goes to the best tier's proof or reviews), or
    when it does not raise it, is sure (`high`) and cites at least one line that exists (_clean keeps only those). Pure."""
    return bool(a.get("raise")) or (a.get("sure") == "high" and bool(a.get("evidence")))


def fast_tier(st: dict) -> str | None:
    """The tier asked first: the fast tier when `fast_first` is on and the questions' tier is the best tier, else None."""
    from ..agentmodels import tier_of
    return "fast" if st.get("fast_first") and tier_of(st.get("tier")) in (None, "best") else None


def ask(root: Path, out_dir: Path, runner, places: list[dict], st: dict, log=None) -> dict:
    """Ask every unanswered place's question (batches in parallel, each call capped), store the answers as they come,
    write the leads and join them to hunt.json. With the fast tier first (fast_tier), only the answers fast_kept keeps
    are stored from its pass; the other places are asked of the best tier in batches of their own. Returns the coverage."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Lock
    say = log or (lambda t: None)
    left = todo(out_dir, places, st)
    bs = batches(left, int(st["batch_places"]))
    lock, spent, done, stopped, again = Lock(), [0.0], [0], [""], []
    first = fast_tier(st)

    def one(batch, tier, items, screen):
        if stopped[0]:
            return
        with lock:
            if st.get("budget_usd") and spent[0] + float(st["min_usd"]) > float(st["budget_usd"]):
                stopped[0] = f"[finders] budget_usd ${float(st['budget_usd']):.2f} reached"
                return
            cap = min(float(st["call_usd"]), max(float(st["budget_usd"]) - spent[0], 0.0)) if st.get("budget_usd") else float(st["call_usd"])
        if hasattr(runner, "tell"):
            runner.tell("finder_ask", items)     # a re-ask counts no unit of its own: the ledger prices the batch as a whole
        try:
            result = runner.run(prompt(batch, st), SCHEMA, Path(root), model=tier or None, max_budget_usd=cap or None)
        except Exception as e:      # noqa: BLE001 -- a budget stop or a failed call: the batches asked so far are kept
            with lock:
                stopped[0] = stopped[0] or f"{type(e).__name__}: {str(e)[:160]}"
            return
        cost = float(getattr(result, "cost_usd", 0) or 0)
        got = _clean(Path(root), batch, getattr(result, "output", None) or {}, getattr(result, "model", "") or "", cost)
        rest = []
        if screen:
            rest = [p for p in batch if key(p) not in got or not fast_kept(got[key(p)])]
            got = {k: a for k, a in got.items() if fast_kept(a)}
        with lock:
            spent[0] += cost
            done[0] += 1
            again.extend(rest)
            doc = load(out_dir)
            doc["answers"].update(got)
            save(out_dir, doc)
        say(f"finders: {batch[0]['class']}: {len(got)} of {len(batch)} place(s) answered, "
            f"{sum(1 for a in got.values() if a['raise'])} raised" + (f", {len(rest)} to the best tier" if screen else "") + f", est. ${cost:.2f}")

    workers = max(int(st.get("parallel") or 1), 1)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(lambda b: one(b, first or st["tier"], 1, bool(first)), bs))
    calls = len(bs)
    if again:
        bs2 = batches(sorted(again, key=lambda p: (p["class"], p["path"], p["line"])), int(st["batch_places"]))
        calls += len(bs2)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(lambda b: one(b, st["tier"], 0, False), bs2))
    cov = coverage(out_dir, places, st, stopped[0], ran=True)
    doc = load(out_dir)
    doc.update({"coverage": cov, "last_cost_usd": round(spent[0], 4), "last_batches": done[0], "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                **({"last_fast_first": {"places": len(left), "to_best_tier": len(again)}} if first else {})})
    save(out_dir, doc)
    write_leads(root, out_dir, places)
    say(f"finders: {done[0]} of {calls} call(s) asked" + (f" ({len(again)} of {len(left)} place(s) asked again of the best tier)" if first else "")
        + f", est. ${spent[0]:.2f}" + (f"; stopped: {stopped[0]}" if stopped[0] else ""))
    return cov


def todo_all(out_dir: Path, places: list[dict], st: dict) -> list[dict]:
    """todo with no max_places cap: every unanswered place in scope."""
    return todo(out_dir, places, {**st, "max_places": 0})


# why a listed place has no answer (coverage_checked.REASONS codes, so the console and the API word them)
NOT_ASKED = ("pr_scope", "area_scope", "budget", "not_run", "part_not_asked")


def coverage(out_dir: Path, places: list[dict], st: dict | None = None, why: str = "", ran: bool = False,
             reason: str = "") -> dict:
    """Per class: places listed, asked (an answer under the current key), raised, not asked, and why each place is not
    asked: outside the pull request's change, another area's step, the budget (the stage ran and stopped, or the cap),
    the stage did not run (a free scan), or the code part was not asked for (`reason`)."""
    have = load(out_dir)["answers"]
    outside = out_of_scope(out_dir, places)
    out, whys = {}, {}
    for p in places:
        c = out.setdefault(p["class"], {"listed": 0, "asked": 0, "raised": 0})
        c["listed"] += 1
        a = have.get(key(p))
        if a:
            c["asked"] += 1
            c["raised"] += bool(a.get("raise"))
            continue
        w = outside.get(key(p)) or reason or ("budget" if ran else "not_run")
        whys[w] = whys.get(w, 0) + 1
    for c in out.values():
        c["not_asked"] = c["listed"] - c["asked"]
    tot = {k: sum(c[k] for c in out.values()) for k in ("listed", "asked", "raised", "not_asked")}
    return {"classes": out, "total": tot, "not_asked_why": whys, "ran": bool(ran), **({"stopped": why} if why else {})}


def record(out_dir: Path, places: list[dict], ran: bool, reason: str = "") -> dict:
    """The coverage when the stage asks nothing (a free scan, no room in the plan), kept for the report."""
    cov = coverage(out_dir, places, ran=ran, reason=reason)
    doc = load(out_dir)
    doc["coverage"] = {**cov, **({"reason": reason} if reason else {})}
    save(out_dir, doc)
    return cov


def summary(out_dir: Path) -> dict | None:
    """The coverage of the last listing in this out dir (finders.json and the stored answers), with the reasons the last
    stage recorded; None when the finders never listed here."""
    from . import load as load_places
    doc = load_places(out_dir)
    if doc is None:
        return None
    last = load(out_dir).get("coverage") or {}
    cov = coverage(out_dir, doc["places"], ran=bool(last.get("ran")), reason=str(last.get("reason") or ""))
    cov["per_kloc"] = round(len(doc["places"]) * 1000 / max(int(doc.get("lines") or 0), 1), 2)
    return cov


def line(cov: dict | None) -> str:
    """The one compact line: 'Known risk places: 212 listed, 180 asked, 9 raised; 32 not asked (21 outside this change,
    11 budget)'. Never 'nothing found' for places not asked."""
    if not cov or not (cov.get("total") or {}).get("listed"):
        return ""
    t, w = cov["total"], cov.get("not_asked_why") or {}
    words = {"pr_scope": "outside this change", "area_scope": "another area's step", "budget": "budget",
             "not_run": "questions not run in this scan", "part_not_asked": "code part not asked for"}
    rest = f"; {t['not_asked']} not asked (" + ", ".join(f"{n} {words.get(k, k)}" for k, n in sorted(w.items(), key=lambda x: -x[1])) + ")" \
        if t["not_asked"] else ""
    return f"Known risk places: {t['listed']} listed, {t['asked']} asked, {t['raised']} raised{rest}"


def raised(out_dir: Path, places: list[dict]) -> list[tuple[dict, dict]]:
    have = load(out_dir)["answers"]
    return [(p, have[key(p)]) for p in places if key(p) in have and have[key(p)].get("raise")]


def write_leads(root: Path, out_dir: Path, places: list[dict]) -> list[dict]:
    """The raised places as general leads (F1, ...), kept in finder_answers.json `leads` and joined to hunt.json."""
    from .questions import CLASSES
    leads = []
    for i, (p, a) in enumerate(sorted(raised(out_dir, places), key=lambda x: (x[1]["matters"] != "worth_doing", x[0]["class"], x[0]["path"],
                                                                            x[0]["line"])), 1):
        at = f"{p['path']}:{p['line']}"
        leads.append({"id": f"F{i}", "pass": "general", "check": p["class"], "vertical": CLASSES[p["class"]].get("vertical", "logic"),
                      "title": a["scenario"][:200], "why": f"{CLASSES[p['class']]['label']}: {a['scenario']}"[:900],
                      "function_at": at, "act_at": (a["evidence"] or [at])[0], "more_at": a["evidence"][1:6],
                      "function": p.get("function") or "", "proof_route": a.get("proof_route") or "none",
                      "matters": a["matters"], "confidence": a["sure"], "scenario": "none", "passes": [1], "finder": key(p)})
    doc = load(out_dir)
    doc["leads"] = leads
    save(out_dir, doc)
    from .. import generalhunt
    generalhunt.attach(out_dir, fresh=True)
    return leads


def leads(out_dir: Path) -> list[dict]:
    return list(load(out_dir).get("leads") or [])
