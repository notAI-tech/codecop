"""The parts of a scan: `database` (database queries), `code` (code issues) and `frontend` (the `ui` kind: needs the
render sandbox), selectable on their own. Without `--parts` a scan runs DEFAULT (`[scan] parts` in codecop.toml).

The line between them: does the proof need the database sandbox (a sandbox database, its test data, or the transaction
kind's throwaway PostgreSQL)? `codecop scan --parts database|code` is a layer over `--only/--skip`: it picks the kinds of
the part (KIND_PART) and the hunt passes of the part (PASS_PART), and `--only/--skip` narrow it further. The default is
both parts, exactly the scan as before. Every table that says which part something belongs to is here, so moving a kind
from one part to the other is one line.

What a part-only scan still does: discovery (it reads the whole repository for both: the entry points and call graph serve
both), the patterns stage (static), and the review of what it measured. A `code` scan builds no sandbox database and no
test data: the query pipeline (rank, baseline, bench, loops, groups, table sizes) and the database kinds do not run.

`<out>/parts.json` keeps which parts this scan was asked for and, per part, the scan that last ran it. The report of a
scan made with `--parts` keeps the other part's stored results of an earlier scan of the same out dir (said as such, with
that scan's id), so a person who runs `--parts code` after `--parts database` sees both and pays for neither twice; a part
that never ran is said as "not run", never "nothing found". findings.json `parts` carries it (bundle, API, console).
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

PARTS = ("database", "code", "frontend")
LABEL = {"database": "Database queries", "code": "Code issues", "frontend": "Frontend"}
# the parts a scan without `--parts` runs; `[scan] parts` in codecop.toml changes it (frontend is opt-in for now)
DEFAULT = ("database", "code")
ENV = "CODECOP_PARTS"
FILE = "parts.json"
SCHEMA_VERSION = 1

# kind -> part. `query` is the database pipeline (statements, advisors, baseline, rewrites, indexes, queries in loops,
# statement groups). A kind missing here is refused by test_kinds (every registered kind has a part).
KIND_PART = {
    "query": "database",
    "dbshape": "database",      # statement shapes the bench measured: needs the query pipeline's sandbox
    "transaction": "database",  # locks and races replayed on the throwaway PostgreSQL (the general prover's findings: code)
    "dbconn": "database",       # database client settings: statement timeouts, pools
    "rls": "database",          # row-level security policies, built in a throwaway PostgreSQL
    "migration": "database",    # migrations that make readers or writers wait, on a sandbox database
    "scale": "database",        # an id list past the driver's bind limit, through the driver on PostgreSQL
    "regex": "code",
    "calls": "code",            # outbound calls, against a stand-in server
    "loop": "code",             # CPU work on an event loop
    "setup": "code",            # something built on every call
    "llm": "code",              # requests to language models: prompt cache, output limits (read from code)
    "resultset": "database",    # whole result sets read into memory: a read of PostgreSQL rows is measured on a throwaway PostgreSQL
    "listed": "code",           # an entry missing from a list the fix history shows is forgotten (read from code)
    "smaller": "code",          # where the repository could lose code (read from its call graph; hints, never findings)
    "testkind": "code",
    "ui": "frontend",           # interactive elements, rendered and probed in the render sandbox (kinds/ui)
}
# the hunts' passes (huntscope.KINDS) -> part. The checklist pass and the general prover follow the general pass.
PASS_PART = {"hunt": "database", "general": "code"}
# agent steps -> part. kind_<name> follows its kind. Any other step (the review of measured fixes, heat, the likely tier)
# serves both parts: its spend is shown as shared.
STEP_PART = {"rank": "database", "assemble": "database", "observed": "database", "scenario": "database", "loops": "database",
             "groups": "database", "profile": "database", "areas": "database", "hunt": "database", "prove": "database",
             "hunt_general": "code", "prove_general": "code", "hunt_checklist": "code", "finder_ask": "code"}
# a step whose name starts with one of these belongs to the part (the frontend's agent steps: ui_render_profile, ui_review...)
STEP_PREFIX = {"ui_": "frontend"}
# a finding of a database kind that the general prover made (it sits in the transaction kind's stage, scenario general)
GENERAL_SCENARIO = "general"


class PartsError(ValueError):
    pass


def parse(text) -> tuple[str, ...] | None:
    """`database`, `code`, `frontend`, `database,code` (`both`: database and code; `all`: every part) -> the parts in PARTS
    order; None/empty -> None (the default parts)."""
    if text is None:
        return None
    items = text if isinstance(text, (list, tuple)) else str(text).split(",")
    names = {str(t).strip().lower() for t in items if str(t).strip()}
    if not names:
        return None
    if "both" in names:
        names = (names - {"both"}) | {"database", "code"}
    if "all" in names:
        names = (names - {"all"}) | set(PARTS)
    bad = sorted(names - set(PARTS))
    if bad:
        raise PartsError(f"unknown part {', '.join(bad)}: one of {', '.join(PARTS)} (or both, all)")
    return tuple(p for p in PARTS if p in names)


def part_of_kind(kind: str) -> str:
    return KIND_PART.get(kind or "query", "database")


def part_of_step(step: str) -> str | None:
    step = step or ""
    if step.startswith("kind_") and step[5:] in KIND_PART:
        return KIND_PART[step[5:]]
    for prefix, part in STEP_PREFIX.items():
        if step.startswith(prefix):
            return part
    return STEP_PART.get(step)


def part_of_finding(f: dict) -> str:
    kind = f.get("kind") or "query"
    if kind == "transaction" and (f.get("scenario") == GENERAL_SCENARIO or str(f.get("id") or "").startswith("general-")):
        return "code"
    return part_of_kind(kind)


def default(config: dict | None = None) -> tuple[str, ...]:
    """The parts a scan without `--parts` runs: `[scan] parts` of codecop.toml (a list or a comma text), else DEFAULT."""
    try:
        return parse(((config or {}).get("scan") or {}).get("parts")) or DEFAULT
    except (PartsError, AttributeError):
        return DEFAULT


def kinds_of(selected: list[str], parts, named: bool = False) -> list[str]:
    """The kinds of `selected` (kinds.selection) that belong to `parts`. None: the DEFAULT parts' kinds, or every kind of
    `selected` when the kinds were `named` (`--only`)."""
    if not parts:
        return list(selected) if named else [k for k in selected if part_of_kind(k) in DEFAULT]
    return [k for k in selected if part_of_kind(k) in parts]


# --- the parts of the running scan (the environment carries them to a multi-engine scan's processes) -----------------

def activate(parts) -> None:
    if parts and tuple(parts) != PARTS:
        os.environ[ENV] = ",".join(parts)
    else:
        os.environ.pop(ENV, None)


def active() -> tuple[str, ...] | None:
    """The parts this scan was asked for with `--parts` (None: both, or no `--parts`)."""
    try:
        return parse(os.environ.get(ENV))
    except PartsError:
        return None


def pass_on(pass_: str | None) -> bool:
    """Does the scan's part selection let this hunt pass run (None: any pass)? Without `--parts` always."""
    on = active()
    if on is None:
        return True
    if pass_ is None:
        return any(p in on for p in PASS_PART.values())
    return PASS_PART.get(pass_, "database") in on


def asks(item: dict) -> bool:
    """May the scan pay to review this lead or finding (the likely tier)? Only an asked part's; without `--parts` all."""
    on = active()
    if on is None:
        return True
    if item.get("_finding") or "outcome" in item and "pass" not in item:
        return part_of_finding(item) in on
    return PASS_PART["general" if item.get("pass") == "general" else "hunt"] in on


def general_prover_on(own: list[str]) -> bool:
    """The general prover runs in the transaction kind's lane; with `--parts code` there is no transaction kind, so it runs
    in the lane of the process that owns the shared kinds."""
    if not pass_on("general"):
        return False
    if "transaction" in own:
        return True
    from . import sharedkinds
    return active() is not None and (not sharedkinds.active() or sharedkinds.owner())


# --- parts.json: what this scan asked for, and the scan that last ran each part --------------------------------------

def _load(out_dir: Path) -> dict:
    try:
        doc = json.loads((Path(out_dir) / FILE).read_text())
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _seen_before(out_dir: Path) -> dict:
    """An out dir from before parts.json: which parts its stage files show an earlier scan ran."""
    out_dir = Path(out_dir)
    found = {}
    db = any((out_dir / f).exists() for f in ("bench.json", "rank.json")) or any(
        (out_dir / "kinds" / f"{k}.json").exists() for k, p in KIND_PART.items() if p == "database" and k != "query")
    code = any((out_dir / "kinds" / f"{k}.json").exists() for k, p in KIND_PART.items() if p == "code") \
        or (out_dir / "prove_general.json").exists()
    try:
        from . import live
        sid = live.load_scan_id(out_dir)
    except Exception:       # noqa: BLE001
        sid = ""
    p = out_dir / "findings.json"
    try:
        spent = spend(((json.loads(p.read_text()).get("agent_budget") or {}).get("spent_by_step")))
    except (OSError, ValueError, AttributeError):
        spent = {}
    for part, yes in (("database", db), ("code", code)):
        if yes:
            at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(p.stat().st_mtime)) if p.exists() else ""
            found[part] = {"scan_id": sid, "at": at, "spent_usd": spent.get(part)}
    return found


def record(out_dir: Path, kinds: list[str], parts, scan_id: str = "", carry: bool = True) -> dict:
    """At the start of a scan: parts.json with the parts asked (by `--parts`, else the parts of the kinds), the earlier
    scan of each part kept. `carry` false (a pull request's scan): the report never shows another commit's results as
    this scan's. Returns the document."""
    out_dir = Path(out_dir)
    doc = _load(out_dir)
    last = doc.get("last") if isinstance(doc.get("last"), dict) else _seen_before(out_dir)
    asked = list(parts) if parts else [p for p in PARTS if any(part_of_kind(k) == p for k in kinds)]
    new = {"schema_version": SCHEMA_VERSION, "asked": asked, "by_parts": bool(parts), "carry": bool(carry), "scan_id": scan_id,
           "kinds": list(kinds), "last": {p: v for p, v in last.items() if p in PARTS and isinstance(v, dict)}}
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / FILE).write_text(json.dumps(new, indent=1))
    except OSError:
        pass
    return new


def finished(out_dir: Path, spent_by_step: dict | None = None) -> None:
    """At the end of a scan: each part it ran is now the part's last scan (with what it spent on it)."""
    doc = _load(out_dir)
    if not doc:
        return
    spent = spend(spent_by_step)
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for p in doc.get("asked") or []:
        doc.setdefault("last", {})[p] = {"scan_id": doc.get("scan_id") or "", "at": at, "spent_usd": spent.get(p)}
    try:
        (Path(out_dir) / FILE).write_text(json.dumps(doc, indent=1))
    except OSError:
        pass


def carried(out_dir: Path) -> list[str]:
    """The parts this scan did not run whose earlier results the report keeps: only for a scan made with `--parts`."""
    doc = _load(out_dir)
    if not doc.get("by_parts") or doc.get("carry") is False:
        return []
    return [p for p in PARTS if p not in (doc.get("asked") or []) and p in (doc.get("last") or {})]


def report_kinds(out_dir: Path, kinds: list[str]) -> list[str]:
    """The kinds the report merges: the scan's, the kinds of a carried part, and the transaction kind's stage for the
    general prover's findings when the code part ran without it (kinds.pipeline.merge keeps only the asked parts' findings
    of it, see keep)."""
    out = list(kinds)
    keep = set(carried(out_dir))
    for k, p in KIND_PART.items():
        if p in keep and k not in out and k != "testkind":
            out.append(k)
    doc = _load(out_dir)
    if "code" in (doc.get("asked") or []) and "transaction" not in out and doc.get("by_parts"):
        out.append("transaction")
    return out


def keep(out_dir: Path, kind: str, findings: list[dict]) -> list[dict]:
    """A kind's stage findings the report shows: all, unless parts.json says a part of them was neither asked nor carried
    (the transaction stage holds both parts' findings)."""
    doc = _load(out_dir)
    if not doc.get("by_parts"):
        return findings
    shown = set(doc.get("asked") or []) | set(carried(out_dir))
    return [f for f in findings if not isinstance(f, dict) or part_of_finding({**f, "kind": f.get("kind") or kind}) in shown]


def shown(out_dir: Path) -> set | None:
    """The parts whose results this out dir's report shows (asked, or carried from an earlier scan); None without `--parts`."""
    doc = _load(out_dir)
    if not doc.get("by_parts"):
        return None
    return set(doc.get("asked") or []) | set(carried(out_dir))


# coverage_checked.PASSES key -> part; the proofs and the likely-issue reviews serve both parts
COVERAGE_PASS_PART = {"hunt": "database", "general": "code", "checklist": "code", "correctness": "database", "finders": "code"}


def mark_coverage(checked: dict, out_dir: Path) -> dict:
    """Repository coverage `checked` of a `--parts` scan: a pass of a part not asked for (nor carried) is `not_asked`, not
    a gap; the statements are `not_asked` when the database part is neither. Nothing changes without `--parts`."""
    on = shown(out_dir)
    if on is None:
        return checked
    checked["parts_asked"] = [p for p in PARTS if p in on]
    from .coverage_checked import reason
    for ps in checked.get("passes") or []:
        q = COVERAGE_PASS_PART.get(ps.get("key"))
        if q and q not in on:
            ps.update(ran=False, not_asked=True, covered=0, of=None, reasons=[{**reason("part_not_asked"), "count": None}])
    top = checked.get("top") or {}
    if "database" not in on:
        top.setdefault("statements", {})["not_asked"] = True
        top["not_looked_at"] = [g for g in top.get("not_looked_at") or [] if g.get("what") != "statements"]
    return checked


# --- what each part ran, found and spent ---------------------------------------------------------------------------

def spend(spent_by_step: dict | None) -> dict:
    """{database: $, code: $, frontend: $, shared: $} from a run's spend by step."""
    out = {**{p: 0.0 for p in PARTS}, "shared": 0.0}
    for step, usd in (spent_by_step or {}).items():
        try:
            v = float(usd or 0.0)
        except (TypeError, ValueError):
            continue
        out[part_of_step(step) or "shared"] += v
    return {k: round(v, 4) for k, v in out.items()}


def _states(fs: list[dict]) -> dict[str, int]:
    from . import fixgroups
    states: dict[str, int] = {}
    for f in fs:
        o = f.get("outcome") or {}
        st = o.get("state") or f.get("status") or "unknown"
        st = "index" if fixgroups.proof_state(f) == "index" else st     # an index to add: its own count, never fixed
        if st == "not_judged" and fixgroups.read_from_code(o.get("reason")):
            st = "read_from_code"       # display only: nothing was run, not "couldn't be tested"
        states[st] = states.get(st, 0) + 1
    return states


def restate(data: dict) -> None:
    """The parts' findings and states counted again from findings.json as written: the block is made at the kinds merge,
    and the review and worth steps after it move outcomes (a measured fix the review called too small is no longer fixed)."""
    for r in (data.get("parts") or {}).get("rows") or [] if isinstance(data.get("parts"), dict) else []:
        if isinstance(r, dict) and r.get("state") != "not_run" and r.get("part") in PARTS:
            fs = [f for f in data.get("findings") or [] if isinstance(f, dict) and part_of_finding(f) == r["part"]]
            r["findings"], r["states"] = len(fs), _states(fs)


def block(out_dir: Path, data: dict, spent_by_step: dict | None = None) -> dict | None:
    """findings.json `parts`: per part, whether it ran in this scan (`ran`), comes from an earlier scan (`earlier`) or was
    not run (`not_run`), with its findings by state and its spend. None for an out dir with no parts.json (a stage command
    on its own)."""
    doc = _load(out_dir)
    if not doc:
        return None
    asked = [p for p in doc.get("asked") or [] if p in PARTS]
    kept = carried(out_dir)
    spent = spend(spent_by_step) if spent_by_step is not None else None
    rows = []
    for p in PARTS:
        fs = [f for f in data.get("findings") or [] if isinstance(f, dict) and part_of_finding(f) == p]
        states = _states(fs)
        state = "ran" if p in asked else "earlier" if p in kept else "not_run"
        last = (doc.get("last") or {}).get(p) or {}
        rows.append({"part": p, "label": LABEL[p], "state": state,
                     "kinds": sorted(k for k, q in KIND_PART.items() if q == p and k != "testkind"),
                     "findings": len(fs) if state != "not_run" else None, "states": states if state != "not_run" else {},
                     "spent_usd": (spent or {}).get(p) if state == "ran" else last.get("spent_usd") if state == "earlier" else None,
                     "earlier": {"scan_id": last.get("scan_id") or "", "at": last.get("at") or ""} if state == "earlier" else None})
        if p == "code" and state == "ran":
            rows[-1]["finders"] = finders_block(out_dir)
    nr = not_read(out_dir)
    if nr and nr.get("majority"):
        for r in rows:      # most source files were never read: a part that ran says on what, never a bare "Ran 0"
            if r["state"] == "ran":
                r["covers"] = {"read": nr["source_files_read"], "of": nr["source_files"]}
    return {"schema_version": SCHEMA_VERSION, "asked": asked, "rows": rows,
            "shared_spent_usd": (spent or {}).get("shared") if spent is not None else None, **({"not_read": nr} if nr else {})}


def not_read(out_dir: Path) -> dict | None:
    """The source files in a language with no reader (coverage_checked.unread, the count `codecop coverage` gives), for
    findings.json `parts.not_read`; None when every server file has a reader or the repository is not on disk."""
    try:
        from . import coverage_checked
        inv = json.loads((Path(out_dir) / "inventory.json").read_text())
        r = (inv.get("repo") or {}).get("root") or ""
        if not r or not Path(r).is_dir():
            return None
        scope = coverage_checked._load(Path(out_dir) / "hunt_scope.json")
        places = set((scope or {}).get("places") or {}) if isinstance(scope, dict) else None
        return coverage_checked.unread(Path(r), inv, scope_files=places)
    except Exception:       # noqa: BLE001 -- the parts block never fails on it
        return None


def finders_block(out_dir: Path) -> dict | None:
    """The code part's known risk places (finders/ask.summary): listed, asked, raised, not asked and why, the one line,
    and the per-class counts (on demand). None when the finders did not list in this out dir."""
    try:
        from .finders import ask
        cov = ask.summary(out_dir)
    except Exception:       # noqa: BLE001 -- the parts block never fails on it
        return None
    if not cov:
        return None
    return {**cov["total"], "not_asked_why": cov.get("not_asked_why") or {}, "line": ask.line(cov),
            "classes": cov.get("classes") or {}, "per_kloc": cov.get("per_kloc")}


def with_spend(block_: dict | None, spent_by_step: dict | None) -> dict | None:
    """The block with this scan's spend per part (the budget summary is written after the report)."""
    if not isinstance(block_, dict):
        return block_
    spent = spend(spent_by_step)
    for r in block_.get("rows") or []:
        if r.get("state") == "ran":
            r["spent_usd"] = spent.get(r["part"])
    block_["shared_spent_usd"] = spent.get("shared")
    return block_


def lines(block_: dict | None) -> list[str]:
    """The terminal's words for the block: one line per part."""
    if not block_:
        return []
    nr = block_.get("not_read") if isinstance(block_.get("not_read"), dict) else {}
    out = [f"  {nr['line']}"] if nr.get("line") else []
    for r in block_.get("rows") or []:
        money = f" · est. ${r['spent_usd']:,.2f}" if isinstance(r.get("spent_usd"), (int, float)) else ""
        on = f" on {r['covers']['read']:,} of {r['covers']['of']:,} source files" if isinstance(r.get("covers"), dict) else ""
        if r["state"] == "not_run":
            out.append(f"  {r['label'].lower():<18} not run in this scan (`--parts {r['part']}` runs it)")
        elif r["state"] == "earlier":
            out.append(f"  {r['label'].lower():<18} {r['findings']} finding(s) from the earlier scan {r['earlier']['scan_id'] or ''} "
                       f"{(r['earlier']['at'] or '')[:10]}{money}, not run again")
        else:
            out.append(f"  {r['label'].lower():<18} {r['findings']} finding(s){on}{money}")
            if (r.get("finders") or {}).get("line"):
                out.append(f"  {'':<18} {r['finders']['line']}")
    if isinstance(block_.get("shared_spent_usd"), (int, float)) and block_["shared_spent_usd"]:
        out.append(f"  {'review, both parts':<18} est. ${block_['shared_spent_usd']:,.2f}")
    return out


def shown_of(block_: dict | None) -> set | None:
    """From a findings.json `parts` block: the parts it shows results of (ran or earlier); None when every part is."""
    if not isinstance(block_, dict) or not block_.get("rows"):
        return None
    on = {r.get("part") for r in block_["rows"] if r.get("state") in ("ran", "earlier")}
    return None if on >= set(PARTS) or on == set(DEFAULT) else on      # the default parts: nothing to say


def pr_line(block_: dict | None) -> str:
    """The pull-request comment's line for a scan that did not run every part, or whose change (or most of the
    repository) is in a language with no reader: '' when neither."""
    nr = (block_ or {}).get("not_read") if isinstance((block_ or {}).get("not_read"), dict) else {}
    unread_ = ""
    if nr.get("in_change") or (nr.get("majority") and nr.get("in_change") is None):
        unread_ = (f"{nr['in_change']:,} of this change's files are not read (no reader for their language). "
                   if nr.get("in_change") else "") + nr["line"]
    if shown_of(block_) is None:
        return unread_
    if unread_:
        return unread_ + " " + pr_line({**block_, "not_read": None})
    ran = [r["label"].lower() for r in block_["rows"] if r.get("state") in ("ran", "earlier")]
    off = [r["label"].lower() for r in block_["rows"] if r.get("state") == "not_run"]
    return (f"Parts: {' and '.join(ran) or 'none'} checked; {' and '.join(off)} not run on this change (not checked, so "
            "nothing is said about them). The repository setting `triggers.pull_request.parts` chooses.")


STATE_WORDS = {"ran": "Ran", "earlier": "From an earlier scan", "not_run": "Not run"}


def html(block_: dict | None) -> str:
    """report.html's parts table: one row per part (state, findings by state, est. spend). '' without a block."""
    if not block_ or not block_.get("rows"):
        return ""
    from html import escape as e
    from . import fixgroups
    rows = []
    nr = block_.get("not_read") if isinstance(block_.get("not_read"), dict) else {}
    for r in block_["rows"]:
        on = f" on {r['covers']['read']:,} of {r['covers']['of']:,} source files" if isinstance(r.get("covers"), dict) else ""
        if r["state"] == "not_run":
            found = "not run in this scan, so nothing was looked for"
        else:
            found = f"{r['findings']} · " + " · ".join(fixgroups.state_count(n, s) for s, n in (r.get("states") or {}).items() if n) \
                if r.get("findings") else "0"
        when = f" ({e(r['earlier']['scan_id'])} {e((r['earlier']['at'] or '')[:10])})" if r.get("earlier") else ""
        money = f"est. ${r['spent_usd']:,.2f}" if isinstance(r.get("spent_usd"), (int, float)) else ""
        fl = (r.get("finders") or {}).get("line") or ""
        if fl:
            found += " · " + fl
        rows.append(f"<tr><td>{e(r['label'])}</td><td>{e(STATE_WORDS[r['state']])}{when}{e(on)}</td><td>{e(found)}</td>"
                    f"<td class=mono>{money}</td></tr>")
    shared = block_.get("shared_spent_usd")
    foot = f"<p class=muted>Review of measured fixes, both parts: est. ${shared:,.2f}</p>" if isinstance(shared, (int, float)) and shared else ""
    return ("<h2>Parts</h2>" + (f"<p><b>{e(nr['line'])}</b></p>" if nr.get("line") else "")
            + "<table><tr><th>Part</th><th>This scan</th><th>Findings</th><th>Spend</th></tr>"
            + "".join(rows) + "</table>" + foot)


# --- the plan: each part its own line, and what the budget gives each ------------------------------------------------

def plan_lines(p: dict, asked) -> list[str]:
    """Before any spend: per part, its items and estimate and what the budget covers of it (value order decides the split
    between parts: one queue, one budget)."""
    from . import budget
    asked = list(asked or PARTS)
    per = {q: {"items": 0, "lo": 0.0, "hi": 0.0, "fit": 0, "fit_mid": 0.0} for q in PARTS}
    shared = {"items": 0, "lo": 0.0, "hi": 0.0}
    for it in p.get("queue") or []:
        q = part_of_step(budget.STEP_OF.get(it.get("kind"), it.get("kind")))
        row = per.get(q) if q else shared
        row["items"] += 1
        row["lo"] += float(it.get("est_low_usd") or 0.0)
        row["hi"] += float(it.get("est_high_usd") or 0.0)
        if q and it.get("fits"):
            row["fit"] += 1
            row["fit_mid"] += (float(it.get("est_low_usd") or 0.0) + float(it.get("est_high_usd") or 0.0)) / 2
    out = ["Parts  each part's questions and what the budget gives it"]
    for q in PARTS:
        r = per[q]
        if q not in asked:
            out.append(f"  {LABEL[q].lower():<18} not run (--parts {','.join(asked)})")
            continue
        covers = "" if p.get("budget_usd") is None else (
            f"; the budget covers {r['fit']} of {r['items']} (about ${r['fit_mid']:,.2f})" if r["items"] else "")
        out.append(f"  {LABEL[q].lower():<18}{r['items']:>6}   est. ${r['lo']:,.2f}–{r['hi']:,.2f}{covers}")
    if shared["items"]:
        out.append(f"  {'both parts':<18}{shared['items']:>6}   est. ${shared['lo']:,.2f}–{shared['hi']:,.2f}")
    if {"database", "code"} <= set(asked) and p.get("budget_usd") is not None:
        a, b = per["database"]["fit_mid"], per["code"]["fit_mid"]
        rest = float(p.get("reserve_low_usd") or 0.0)
        out.append(f"  split of ${p['budget_usd']:,.2f}: database queries about ${a:,.2f}, code issues about ${b:,.2f}"
                   + (f", review ${rest:,.2f} kept" if rest else "") + " (one queue, value order; est.)")
    return out
