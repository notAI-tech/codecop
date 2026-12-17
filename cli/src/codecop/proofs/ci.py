"""A pushed change's proof (`codecop ci proofs`, the pull-request job): the list for base..head, the proof that came with
the change, CodeCop's own run of every row that has none, one artifact.

    run(root, out, base, head, came=..., run_missing=True, only_codecop_proof=False) -> the proofs.json document
    judge(items, require, ...)                                                     -> the counts, the open rows, the gate
    section(summary, cell, code)                                                   -> the comment's proof section (lines)

proofs.json: {"schema_version", "list": <what_to_prove>, "records": [<record lines, schemas/proof.schema.json>],
"came": [record ids that arrived], "ran": [record ids this run made], "summary": <judge>}. No machine path is in it:
a recording is named by its sha256 and found as proofs/files/<sha256><ext> beside it.

The records that came are data someone else wrote: only the schema's fields are kept, a record of an item that is not
in this change's list is counted and dropped, and every record is still checked against the checkout (store.fresh): a
proof of code that changed since is stale here too. A record that came saying `by: codecop` is refused: anyone can
write that line, and nothing here re-measures it. CodeCop's own records of an earlier push arrive apart, from the
console that stored them out of a job's proofs.json (`own`, <out>/proofs/own.jsonl): only those are reused, and only
while the item's fingerprint and cited lines still match the checkout. Every row's proof is a read of the code or a
sandbox measurement: no model is asked for it. One step may ask a model: which questions the change gets (refine.py), and
only when the job says a model is set up for it (CODECOP_PROOF_PICK=model; its spend is capped, in the ledger under
<out>/proofs/refine and in summary.ran). Without that, or when a pick your agent made for the same base and head came
with the change (<out>/proofs/pick.json), no model is asked. A row CodeCop cannot run (a screen with no render profile,
other code) stays without proof, with the reason.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from . import _list, items as IT, store

SCHEMA_VERSION = 1
FILE = "proofs.json"
HOME = "proofs"                 # <out>/proofs/: records.jsonl, files/, sandbox/, render/, came.jsonl (what arrived)
CAME = "came.jsonl"
OWN = "own.jsonl"               # CodeCop's own records of an earlier push of this change, sent by the console
RUNS = ("query", "loop", "model_call", "screen")       # the kinds CodeCop proves itself; `code` takes a test run's output
# Kinds whose proof is CodeCop's own measurement or read, never a recording: a Claimed state of one (a run someone says
# was made elsewhere, such as the local CLI's) does not stop CodeCop's own run here; the newer record then stands.
RUNS_OVER_CLAIM = ("query", "loop", "model_call")
CODE_WHY = "CodeCop does not run a change's tests yet: attach the test run's output or a recording (Claimed), or record a blocker"
EV_KEYS = store.rules.EV_KEYS
CHECK_WHY = "a question: the agent answers it in its form"
PICK = "pick.json"              # the pick your agent made for this change, sent by the console: {base, head, rows}
PICK_USD = 1.00                 # what the model's picks may spend per change in a pull-request job (CODECOP_PROOF_PICK_USD lowers or raises it)
PICK_PASSES = 2
NO_MODEL = "no model is set up for this check"


def pick_settings(home: Path, env=None) -> tuple[dict, bool]:
    """(the pick settings of a pull-request job, whether a model may be asked). The job decides, never the repository's
    codecop.toml: CODECOP_PROOF_PICK=model when the organisation's model is set up for the job, CODECOP_PROOF_PICK_USD
    its cap for the change; a pick that came with the change is read from <home>/pick.json."""
    env = os.environ if env is None else env
    model = str(env.get("CODECOP_PROOF_PICK") or "").strip().lower() == "model"
    try:
        cap = max(float(env.get("CODECOP_PROOF_PICK_USD") or PICK_USD), 0.0)
    except ValueError:
        cap = PICK_USD
    st: dict = ({"agent_pick": "on", "pick_by": "model", "agent_pick_max_usd": cap, "agent_pick_max_passes": PICK_PASSES} if model
                else {"agent_pick": "off", "pick_off_why": NO_MODEL})
    try:
        pushed = json.loads((Path(home) / PICK).read_text())
        if isinstance(pushed, dict):
            st["pushed_pick"] = pushed
    except (OSError, ValueError):
        pass
    return st, model


# ---- what arrived -------------------------------------------------------------------------------------------------------

def _text(v, n: int) -> str:
    return " ".join(str(v or "").split())[:n]


def clean(rec, own: bool = False) -> dict | None:
    """One arrived record with only the schema's fields, or None when it is not a record. A recording's file keeps its
    name, hash and size: the path on the machine that made it and the copy kept there are not ours. `by: codecop` is
    kept only from the `own` file (CodeCop's earlier records, sent by the console), and that file holds nothing else."""
    if not isinstance(rec, dict) or rec.get("type") not in store.TYPES or rec.get("by") not in store.BY:
        return None
    if (rec["by"] == "codecop") != own:
        return None
    at = rec.get("at") if isinstance(rec.get("at"), dict) else {}
    if not isinstance(rec.get("item"), str) or not rec["item"] or not isinstance(at.get("fingerprint"), str):
        return None
    out = {"schema_version": 1, "type": rec["type"], "id": _text(rec.get("id"), 40), "item": rec["item"][:40], "slot": _text(rec.get("slot"), 80),
           "kind": rec.get("kind") if rec.get("kind") in IT.KINDS else "", "where": _text(rec.get("where"), 400),
           "state": _text(rec["state"], 80) if isinstance(rec.get("state"), str) and rec["state"] else None, "by": rec["by"],
           "at": {"commit": _text(at.get("commit"), 64), "dirty": bool(at.get("dirty")), "fingerprint": at["fingerprint"][:80],
                  **{k: _text(at[k], 80) for k in ("base", "asked") if isinstance(at.get(k), str) and at[k]}},
           "when": _text(rec.get("when"), 40)}
    if not out["id"] or not out["kind"]:
        return None
    try:        # what the agent said a row or state led to: on any record, and the whole of a `said` one
        out.update(store.found_of(rec.get("found"), rec.get("because")) if rec.get("found") else {})
    except ValueError:
        return None
    if rec["type"] == "said":
        return out if out.get("found") and rec["by"] in ("agent", "person") else None
    if rec["type"] == "approval":       # a person's, or an agent's that says its user confirmed it; never CodeCop's
        out.update(reason=_text(rec.get("reason"), 2000), user_confirmed=rec.get("user_confirmed") is True)
        return out if out["reason"] and (rec["by"] == "person" or (rec["by"] == "agent" and out["user_confirmed"])) else None
    if rec["type"] == "blocker":
        out["reason"] = _text(rec.get("reason"), 2000)
        res = rec.get("resolution") if isinstance(rec.get("resolution"), dict) else {}
        if res.get("action") == "not_needed":       # a person's answer on the server: the row needs no proof
            out["resolution"] = {"action": "not_needed", "why": _text(res.get("why"), 1000), "by": _text(res.get("by"), 200)}
        return out if out["reason"] else None
    basis, outcome = rec.get("basis"), rec.get("outcome")
    if basis not in store.BASES or outcome not in store.OUTCOMES or out["state"] is None:
        return None
    if (basis == "claimed") == (rec["by"] == "codecop"):
        return None                 # what CodeCop ran is never claimed; a recording someone made is never CodeCop's
    ev_in = rec.get("evidence") if isinstance(rec.get("evidence"), dict) else {}
    ev = {k: ev_in[k] for k in EV_KEYS if k != "comparison" and isinstance(ev_in.get(k), (str, int, float, dict))}
    ev.update(store.rules.comparison_fields(rec))
    f = ev_in.get("file") if isinstance(ev_in.get("file"), dict) else None
    if f and isinstance(f.get("sha256"), str):
        ev["file"] = {"path": Path(str(f.get("path") or "recording")).name[:200], "sha256": f["sha256"][:64], "bytes": int(f.get("bytes") or 0)}
    lines = [ln for ln in ev_in.get("lines") or [] if isinstance(ln, dict) and isinstance(ln.get("file"), str)] if isinstance(ev_in.get("lines"), list) else []
    if lines:
        ev["lines"] = [{"file": ln["file"][:400], "line": int(ln.get("line") or 0), "text": _text(ln.get("text"), 240), "sha": _text(ln.get("sha"), 32)}
                       for ln in lines[:50]]
    out.update(basis=basis, outcome=outcome, evidence=ev, result=_text(rec.get("result"), 600))
    return out


def read_came(path: Path | None, own: bool = False) -> tuple[list[dict], dict]:
    """(records, {lines, refused}) of the file the proof arrived in: one record a line, or {"records": [...]}. No file:
    none came. `own`: the file of CodeCop's own earlier records (clean)."""
    got: list = []
    if path is None or not Path(path).is_file():
        return [], {"file": False, "lines": 0, "refused": 0}
    text = Path(path).read_text(errors="replace")
    try:
        doc = json.loads(text)
        got = doc.get("records") or [] if isinstance(doc, dict) and "records" in doc else [doc] if isinstance(doc, dict) else doc if isinstance(doc, list) else []
    except ValueError:
        for line in text.splitlines():
            if line.strip():
                try:
                    got.append(json.loads(line))
                except ValueError:
                    got.append(None)
    recs = [c for c in (clean(r, own) for r in got) if c is not None]
    return recs, {"file": True, "lines": len(got), "refused": len(got) - len(recs)}


def _public(rec: dict) -> dict:
    """A record as the artifact carries it: no path of this machine."""
    ev = dict(rec.get("evidence") or {})
    ev.pop("ask_path", None)
    ev.pop("comparison", None)
    ev.update(store.rules.comparison_fields(rec))
    if isinstance(ev.get("file"), dict):
        f = ev["file"]
        ev["file"] = {"path": Path(str(f.get("path") or "")).name, "sha256": f.get("sha256"), "bytes": f.get("bytes")}
    return {**rec, **({"evidence": ev} if rec.get("type") == "proof" else {})}


# ---- the rule ----------------------------------------------------------------------------------------------------------

def _row(it: dict, why: dict) -> dict:
    bad = [p for p in store.rules.judged(it) if p["status"] not in ("shown", "trade_off", "claimed", "approved", "not_needed")]
    first = bad[0] if bad else {}
    c = it.get("confirmed") or {}
    problem = store.rules.problem_of(it)
    # a done row listed for its problem (fixed, or left): what the agent said it found, not "nothing was recorded"
    told = next((s for s in it.get("said") or [] if s.get("found") == problem and not s.get("flag")), None) if problem else None
    if c:
        reason = f"the agent confirmed a problem and did not fix it: {c.get('because') or 'no reason given'}"
    elif first.get("status") == "blocked":
        reason = f"{first.get('by') or 'agent'}: {first.get('reason') or 'no reason given'}"
    elif first.get("status") == "stale":
        reason = first.get("why") or "the item changed since it was recorded"
    elif first.get("status") == "not_shown":
        reason = first.get("result") or "CodeCop's run shows a problem"
    elif first.get("status") == "claimed":
        reason = "a recording CodeCop did not make; here only CodeCop's own proof counts"
    elif first.get("state") == IT.FIGURES and first.get("status") == "missing":
        reason = "the new query's own timings were not given (a Required answer here): time it and answer the row"
    elif not bad and told:
        reason = told.get("words") or f"Agent says: {problem} — {told.get('because') or 'no reason given'}"
    else:
        reason = why.get(it["id"]) or "nothing was recorded for it"
    if first.get("status") in ("blocked", "stale") and why.get(it["id"]) and it["kind"] in RUNS:
        reason += f"; CodeCop's own run: {why[it['id']]}"
    what = it.get("what") or ""
    run = (it.get("detail") or {}).get("run") if it.get("check") == "long_run" else None
    if isinstance(run, dict) and run.get("unit"):       # a Long run's comment line names its job, the question is on the page
        what = f"Long run `{run['unit']}`"
    return {"id": it["id"], "kind": it["kind"], "what": what, "where": it.get("where") or "", "words": it["words"],
            "states": [c["state"]] if c.get("state") else [p["state"] for p in bad], "why": reason[:500], "fails": bool(it.get("fails")),
            "problem": problem,
            # why CodeCop's own run in this check did not prove it ("" when it did not try): what a person who sent a
            # blocker to the runner is told
            "codecop": str(why.get(it["id"]) or "")[:500]}


def judge(items: list[dict], require: bool = False, *, came: set | None = None, why: dict | None = None, coverage: str = "",
          own: list[dict] | None = None) -> dict:
    """The counts and the gate of one list (items as what_to_prove gives them, with their proof applied; rules.py counts
    rows). `rows`: the open rows (no proof, or a problem confirmed and not fixed), each with `fails` (it fails the check
    when proof is required) and `problem`; only those with `fails` fail it. `problems`: the asked rows that led to a
    problem (fixed or left), for the comment. `came`: the ids of the records that arrived with the change (a done row is
    the agent's when every record it stands on arrived). `why`: {item id: reason} from this run."""
    came, why = came or set(), why or {}
    from . import outcomes
    c = store.counts(items, own)
    done_rows = [it for it in items if it.get("counted") == "done"]
    from_change = sum(1 for it in done_rows if {p.get("record") for p in it.get("proof") or []} <= came and it.get("proof"))
    rows = [_row(it, why) for it in items if it.get("counted") == "open"]
    problems = [_row(it, why) for it in items if store.asks(it) and store.rules.problem_of(it) and it.get("counted") != "open"]
    trade = [{"id": it["id"], "what": it.get("what") or "", "where": it.get("where") or "", "state": p["state"], "cost": store.rules.cost_of(p.get("result") or "")}
             for it in done_rows for p in it.get("proof") or [] if p["status"] == "trade_off"]
    failing = [r for r in rows if r["fails"]]
    failed = bool(require and failing)
    from .brief import recorded_of      # the comment's count lines: screens recorded, query limits, approved rows
    return {**{k: c[k] for k in ("items", "of", "done", "approved", "open", "optional", "confirmed", "skipped")}, "agent": c["agent"], "strip": c["strip"],
            "outcomes": outcomes.summarize({"items": items}, compact=True)["counts"],
            "recorded": recorded_of(items),
            "by": {"change": from_change, "codecop": len(done_rows) - from_change}, "rows": rows, "problems": problems, "trade_offs": trade,
            "coverage": coverage, "require": bool(require), "failed": failed,
            "reasons": [f"{len(failing)} changed item{'s' if len(failing) != 1 else ''} without proof (proof is required to merge)"] if failed else []}


def gate(summary: dict | None, require: bool) -> dict:
    """The summary with the gate applied now (`codecop ci compare` knows whether proof is required)."""
    s = dict(summary or {})
    n = sum(1 for r in s.get("rows") or [] if r.get("fails"))
    s["require"] = bool(require)
    s["failed"] = bool(require and n)
    s["reasons"] = [f"{n} changed item{'s' if n != 1 else ''} without proof (proof is required to merge)"] if s["failed"] else []
    return s


# ---- the run ------------------------------------------------------------------------------------------------------------

def run(root: Path, out: Path, base: str | None = None, head: str | None = None, *, came: Path | None = None, own: Path | None = None,
        run_missing: bool = True, only_codecop_proof: bool = False, say=None, required: list[str] | None = None, runner=None,
        budgets: dict | None = None) -> dict:
    """List, take what arrived, run what is missing, write <out>/proofs.json. Raises change.ChangeError when the change
    cannot be read. `required`: the hosted setting proof.required (else [prove] required). The questions are picked by the
    model set up for the job when there is one (pick_settings), by the pick that came with the change when it is of this
    base and head, else in CodeCop's order. `runner`: the agent runner (tests)."""
    root, out = Path(root).resolve(), Path(out).resolve()
    say = say or (lambda text: None)
    home = out / HOME
    store.use(home, out)
    try:
        t0 = time.monotonic()
        pick, model = pick_settings(home)
        # a statement the agent gave as the app sends it (a row CodeCop could not read whole) is read before the list is
        # built, so the row holds it here too: CodeCop names what grows in it and runs it
        have0 = {r.get("id") for r in store.load(root)}
        for rec in read_came(came if came is not None else home / CAME)[0]:
            if rec.get("state") == store.rules.SENT_STATE and rec.get("id") not in have0:
                store.append(root, rec)
                have0.add(rec.get("id"))
        doc, found, st, config = _list(root, base, head, required=required, refine_agent=model, runner=runner, pick={**(pick or {}), **(budgets or {})})
        ca = doc.get("check_again") or {}
        if ca.get("words"):
            say(f"questions: {len(ca.get('rows') or [])} asked of {ca.get('of', 0)} possible · {ca['words']}")
        ids = {it["id"] for it in doc["items"]}
        arrived, got = read_came(came if came is not None else home / CAME)
        earlier, _ = read_came(own if own is not None else home / OWN, own=True)
        have = {r.get("id") for r in store.load(root)}
        came_ids: set = set()
        own_ids: set = set()
        other = 0
        slots = {it.get("slot") for it in doc["items"]}
        # oldest first, whichever file a record is in: the newest record of an item and state stands (store.apply)
        for rec in sorted([(r, False) for r in arrived] + [(r, True) for r in earlier], key=lambda x: x[0].get("when") or ""):
            rec, mine = rec
            if rec["item"] not in ids and rec.get("slot") not in slots and not (
                    rec.get("found") and (rec.get("at") or {}).get("base") == found["change"]["base"]):
                other += 0 if mine else 1   # a record of an item this change does not list (another commit's): not used
                continue
            (own_ids if mine else came_ids).add(rec["id"])
            if rec["id"] not in have:
                store.append(root, rec)
                have.add(rec["id"])
        say(f"proof that came with the change: {len(came_ids)} record{'s' if len(came_ids) != 1 else ''}"
            + (f", {got['refused']} not a record" if got["refused"] else "") + (f", {other} of items not in this change" if other else "")
            + ("" if got["file"] else " (none came)")
            + (f"; {len(own_ids)} of CodeCop's own from an earlier push" if own_ids else ""))
        strict = only_codecop_proof or bool(st["only_codecop_proof"])
        items = store.apply(found["items"], store.load(root), root, strict, base=found["change"]["base"])
        ran: list[str] = []
        why: dict[str, str] = {}
        rows_run = not_run = 0
        limit = int(st.get("ci_run_max", 1000))
        from . import run as R
        engines = _scan_engines(out)
        if len(engines) == 1:       # the check's scan settled the repository's one engine: a statement whose engine the
            for ref in found["ctx"]["sites"].values():      # readers could not tell is measured on it
                if isinstance(ref.get("site"), dict) and not ref["site"].get("engine"):
                    ref["site"]["engine"] = engines[0]
        sizes_left = int(st.get("ci_sizes_max", 3))     # a new read's three sizes take minutes: CodeCop runs them for so many rows a check
        # the reads that matter first: on a request path or with an expected value, before one-off reads in migrations
        hot = lambda it: (bool(re.search(r"(?i)(^|/)(migrations?|alembic|versions|migrate)/", it.get("file") or "")),       # noqa: E731
                          not ((it.get("detail") or {}).get("limit") or {}).get("expected"))
        for it in sorted(items, key=lambda it: hot(it) if it.get("kind") == "query" else (True, True)):
            # an approved or not-needed state is settled by a person's word: never run, so never turned into something else
            states = [p["state"] for p in it["proof"] if p["status"] not in ("approved", "not_needed") and (
                not store.done(p["status"], strict) or (p["status"] == "claimed" and it["kind"] in RUNS_OVER_CLAIM)
                # a new query's sizes the agent skipped (it could not run them where it was): CodeCop runs them here
                or (p["status"] == "blocked" and p["state"] == IT.FIGURES))]
            if IT.FIGURES in states and (sizes_left <= 0 or ((it.get("detail") or {}).get("limit") or {}).get("nothing")):
                states.remove(IT.FIGURES)
            elif IT.FIGURES in states:
                sizes_left -= 1
            if it["kind"] == "check":
                # an answer that came with the change: CodeCop runs it itself where it can (a Pattern: its two texts, and
                # near misses of growing length, timed); its record then stands beside the agent's
                try:
                    rec = R.rerun_answer(root, found["change"], it) if run_missing else None
                except Exception:       # noqa: BLE001 -- the answer stays the agent's word
                    rec = None
                if rec is not None:
                    ran.append(rec["id"])
                    say(f"  {it['where']}: answer: {store.words_of(store.status_of(rec), rec.get('evidence'), '', rec.get('result') or '')}")
                elif states:
                    why[it["id"]] = CHECK_WHY
                continue
            cannot_today = store.not_checked(it)
            if states and it["kind"] in RUNS and all(s in cannot_today for s in states):
                why[it["id"]] = str(cannot_today[states[0]])
                continue
            if not states:
                continue
            if it["kind"] not in RUNS:
                why[it["id"]] = CODE_WHY
                continue
            if not run_missing:
                why[it["id"]] = "not run (the run of missing proof was switched off)"
                continue
            if it["kind"] == "screen" and os.environ.get("CODECOP_EXEC_FORK") == "1":
                why[it["id"]] = "a fork's screens are not rendered here: rendering runs the change's own frontend code"
                continue
            if rows_run >= limit:
                not_run += 1
                why[it["id"]] = f"not run: over [prove] ci_run_max = {limit} rows a check"
                continue
            rows_run += 1
            try:
                recorded, cannot = R.run_states(root, found["change"], it, states, found, st, config)
            except Exception as e:      # noqa: BLE001 -- one row's trouble is that row's reason, never the list's
                recorded, cannot = [], [{"state": states[0], "why": f"CodeCop's run stopped ({type(e).__name__}: {str(e)[:200]})"}]
            ran += [r["id"] for r in recorded]
            if cannot:
                why[it["id"]] = "; ".join(dict.fromkeys(str(c.get("why") or "") for c in cannot))[:500]
                if it["kind"] == "query":       # the sandbox could not measure it: nobody can prove a query row another
                    for c in cannot:            # way, so it reads "not checked yet" and never fails the check; a new read's
                        if c["state"] != IT.FIGURES:      # sizes stay asked: the agent can still measure them
                            it.setdefault("not_checked", {})[c["state"]] = str(c.get("why") or "not measured")[:300]
            say(f"  {it['where']}: " + ", ".join([f"{r['state']}: {store.words_of(store.status_of(r), r.get('evidence'), '', r.get('result') or '')}" for r in recorded]
                                               + [f"{c['state']}: not proven here" for c in cannot]))
        records = store.load(root)
        items = store.apply(found["items"], records, root, strict, base=found["change"]["base"])
        found["own"] = doc["own"] = store.own_says(records, items, found["change"]["base"])
        from . import coverage
        doc["items"], doc["coverage"] = items, coverage(found, items, st)
        summary = judge(items, False, came=came_ids, why=why, coverage=doc["coverage"]["line"].split(". ")[0] + ".", own=found["own"])
        if widgets := (doc.get("ui_changes") or {}).get("elements"):
            from collections import Counter
            from .source_trace import sql_counts
            summary["ui_sql"], summary["ui_partial"] = sql_counts(widgets)
            summary["ui_linked"] = sum(bool(w.get("routes")) for w in widgets)
            summary["ui_counts"] = dict(Counter(widget["kind"] for widget in widgets))
        summary["only_codecop_proof"] = strict
        summary["came"] = {"records": len(came_ids), "refused": got["refused"], "other_items": other, "file": got["file"]}
        # CodeCop's own records of an earlier push that still stand here: rows it did not have to run again
        kept = {p.get("record") for it in items for p in it.get("proof") or [] if p["status"] != "stale"}
        summary["earlier"] = {"records": len(own_ids), "current": len(own_ids & kept)}
        # the one step that may ask a model: the pick of the questions, when it ran in this job (its spend is this run's;
        # a pick kept from an earlier job of the same base cost nothing now)
        passes = int(ca.get("passes_now") or 0)
        spent = round(float(ca.get("cost_now") or 0.0), 4)
        summary["ran"] = {"rows": rows_run, "records": len(ran), "not_run_over_limit": not_run, "seconds": round(time.monotonic() - t0, 1),
                          "agent_calls": passes, "spent_usd": spent}
        summary["picked"] = {"by": ca.get("picked_by") or "", "words": ca.get("words") or "", "asked": len(ca.get("rows") or []),
                             "of": int(ca.get("of") or 0), "cost_usd": spent}
        if doc.get("said"):
            summary["said"] = doc["said"]
        summary.update(limits_of(items, doc.get("expected")))
        if (doc.get("exceptions") or {}).get("added"):      # security exceptions the change adds: one line while unconfirmed
            summary["exceptions"] = doc["exceptions"]
        from . import advice
        if doc.get("review_suggestions"):
            doc["hints"] = advice.shared_hints(doc)
            messages = advice.lines(doc, "customer_message")
            if messages:
                summary["customer_messages"] = len(messages)
        sm = doc.get("smaller") or {}
        if sm.get("hints") or sm.get("count"):     # the "Could be smaller" hints: one line on the pull request, never a row, never failing it
            summary["smaller"] = {"lines": int(sm.get("lines") or 0), "hints": (sm.get("hints") or [])[:5],
                                  **({"count": sm["count"]} if sm.get("count") else {})}
        from . import tenant as TN
        tline = TN.pr_line(items)
        if tline:       # rows of one tenant only: one line, only while a Problem found remains
            summary["tenant"] = {"line": tline}
        lg = logic_of(out, doc["change"].get("commit") or "")
        if lg is not None:      # the change's logic (`codecop ci logic`): a part of the list, one line in the comment
            doc["logic"] = lg
            from ..archmap import change as logic_change
            summary["logic"] = logic_change.summary(lg)
        result = {"schema_version": SCHEMA_VERSION, "head": doc["change"]["commit"], "list": doc,
                  "records": [_public(r) for r in records if r["item"] in ids or r["id"] in came_ids or r["id"] in own_ids],
                  "came": sorted(came_ids), "ran": ran, "summary": summary}
        for it in result["list"]["items"]:
            for p in it.get("proof") or []:
                if isinstance(p.get("evidence"), dict):
                    p["evidence"] = _public({"type": "proof", "evidence": p["evidence"]})["evidence"]
        (out / FILE).write_text(json.dumps(result, ensure_ascii=False, default=str))
        return result
    finally:
        store.use(None)


def logic_of(out: Path, head: str) -> dict | None:
    """<out>/logic.json when it is of this head (or names none: a change that was not read)."""
    try:
        doc = json.loads((Path(out) / "logic.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or (doc.get("head") and head and doc["head"] != head):
        return None
    return doc


def _scan_engines(out: Path) -> list[str]:
    """The engines of the scan in this out dir (findings.json of the dir, or of its engine folders)."""
    found = []
    for d in [out] + (sorted(x for x in out.iterdir() if x.is_dir() and x.name != HOME) if out.is_dir() else []):
        try:
            e = json.loads((d / "findings.json").read_text()).get("engine")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(e, str) and e and e not in found:
            found.append(e)
    return found


def load(out: Path) -> dict | None:
    try:
        doc = json.loads((Path(out) / FILE).read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def rules_figures(it: dict) -> dict | None:
    """A query row's sizes state, when it asks for them and nothing settles that nothing grows."""
    if store.rules.FIGURES_STATE not in (it.get("must_show") or []):
        return None
    if str((it.get("not_checked") or {}).get(store.rules.FIGURES_STATE) or "").startswith("nothing grows"):
        return None
    return next((p for p in it.get("proof") or [] if p.get("state") == store.rules.FIGURES_STATE), {"state": store.rules.FIGURES_STATE})


def limits_of(items: list[dict], expected: dict | None) -> dict:
    """The comment's lines on sizes: {limits: [{id, where, line, verdict}] for each new read measured at its sizes (CodeCop's
    limit), expected: {recorded: [line], missing: [line]} for the change's files}."""
    out = []
    for it in items:
        f = it.get("figures") or {}
        if it.get("kind") == "query" and f.get("figures"):
            spec = (it.get("detail") or {}).get("limit") or {}
            lim = f.get("limit") or store.rules.limit_of(f["figures"], spec)
            out.append({"id": it["id"], "where": it.get("where") or "", "verdict": lim.get("verdict") or "",
                        "line": store.rules.limit_line({**it, "figures": {**f, "limit": lim}})})
    # a new read nobody measured (no sizes from CodeCop or the agent): named, never silent, whatever the rows' words
    unmeasured = []
    for it in items:
        if it.get("kind") != "query" or rules_figures(it) is None or (it.get("figures") or {}).get("figures"):
            continue
        p = rules_figures(it)
        if p.get("status") in ("approved", "not_needed"):
            continue
        why = (store.rules.not_measured(it) or p.get("why") or p.get("reason") or "no sizes recorded")
        unmeasured.append({"id": it["id"], "where": it.get("where") or "", "name": it.get("symbol") or it.get("what") or "",
                           "why": str(why)[:200]})
    ex = expected or {}
    return {"limits": out[:10], "not_measured": unmeasured[:10], "expected": {"recorded": list(ex.get("recorded") or [])[:5],
                                             "missing": [m["line"] if isinstance(m, dict) else str(m) for m in ex.get("missing") or []][:3]}}


# ---- the comment --------------------------------------------------------------------------------------------------------

EXPECTED_LINK = "<!-- codecop:expected -->"     # the publisher turns "Expected and limits" before it into a link to the console list

MORE = "<!-- codecop:proof-more -->"    # the publisher turns "N more in the console." before it into a link


def smaller_line(s: dict | None, cell=str) -> list[str]:
    """The "Could be smaller" count line, only when a hint remains: "This change could be about N lines smaller · [view]"
    (brief.py's link placeholder: the publisher makes it a link to the change page)."""
    from ..kinds.smaller import change as smaller_change
    from . import brief
    text = smaller_change.pr_line((s or {}).get("smaller"))
    return [cell(text) + f" · [view]({brief.CHANGE})"] if text else []


def tenant_line(s: dict | None, cell=str) -> list[str]:
    """"1 query can return another tenant's rows · [view]", only while one does (tenant.pr_line)."""
    from . import brief
    text = ((s or {}).get("tenant") or {}).get("line") or ""
    return [cell(text) + f" · [view]({brief.CHANGE})"] if text else []


def section(s: dict | None, cell=str, code=lambda t: f"`{t}`", max_rows: int = 5) -> list[str]:
    """The pull-request comment's proof part, short (brief.py): the strip as its heading, at most `max_rows` lines that
    need a person, one count line per kind (screens, queries, expected values, could be smaller) linking to the console."""
    from . import brief
    lines = brief.section(s, cell, code, most=max_rows) + tenant_line(s, cell) + smaller_line(s, cell)
    count = (s or {}).get("customer_messages")
    if type(count) is int and count > 0:
        lines.append(f"Review {count} customer-facing message{'s' if count != 1 else ''} · [view]({brief.CHANGE})")
    return lines
