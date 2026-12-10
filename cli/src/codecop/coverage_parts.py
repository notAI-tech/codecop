"""Coverage per engine and per part, and what failed: two blocks of the repository coverage object.

`engines(...)` -> `coverage.repository.engine_parts`: for every engine the scan had (and the sites whose engine is not
known), each part scanned on it (reads, writes, index suggestions, loops, the kinds that depend on the engine) with
counts a person can check: found, judged, of those measured, and not judged by reason. The kinds that do not depend on
the engine (regex, calls, transactions...) are judged once per scan and come last, as one group of their own.

`failures(...)` -> `coverage.repository.failures`: a stage that could not finish (the sandbox crashed or would not
start, a stage raised or stopped, an engine's process died), an agent call that failed, and the run budget reached, each
with the engine, the stage, the reason and how many items it left unjudged. Read from the files the scan already writes
(stages.json, incomplete.json, engines.json, bench.json) so a saved run's report shows it when made again. A scan where
everything finished has none.

Both are counted from the same rows as the rest of the coverage object; `codecop report`, `codecop coverage`, the upload
and the console read them from there. Never raise: a block that cannot be made is left out.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

JUDGED = ("fixed", "blocked", "nothing_to_gain")
SANDBOX_STAGES = ("baseline", "measure_first", "bench")
SANDBOX_REASONS = ("bench_not_run", "sandbox_lost")     # statements left unmeasured when the sandbox stopped
# a stage's title in incomplete.json that runs on the sandbox (stages.json keys rows by stage name, and several bench
# stages share the name "bench": an older run keeps only the last one there)
SANDBOX_TITLE = re.compile(r"^(baseline pass|measure first|prove|follow up: prove)")
STAGE_TITLES = {"baseline": "baseline pass", "measure_first": "measure first", "bench": "prove on the sandbox",
                "rank": "rank", "profile": "table sizes", "agent step": "agent step", "discover": "discover"}
CONTINUE = "codecop scan --continue"
STOPPED_WHY = re.compile(r"sandbox server stopped while running this candidate \(([^:()]+)")
MAX_REASONS = 12


def _load(path: Path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def _label(code: str, family: str, kind: str = "") -> str:
    """Short words for a reason code; the code itself (spaced) when nobody has words for it."""
    try:
        if family == "statements":
            from . import coverage_reasons as R
            return R.get(code).label
        if family == "kind":
            from . import kinds
            return kinds.reason_words(kind, code)
        if family == "indexes":
            from .advisor_view import REASON_WORDS
            if code in REASON_WORDS:
                return _short(REASON_WORDS[code])
        from .report import REASON_LABEL
        if code in REASON_LABEL:
            return _short(REASON_LABEL[code])
        if family == "loops":
            from .loopbench import WORDS
            if code in WORDS:
                return _short(WORDS[code])
    except Exception:  # noqa: BLE001 -- words are never worth the coverage
        pass
    return code.split(".", 1)[-1].replace("_", " ")


def _short(text: str) -> str:
    """The first clause of a long label, after its "Not judged: " style lead."""
    head, sep, rest = text.partition(": ")
    if sep and len(head) < 40 and head[:1].isupper():
        text = rest
    text = text.split("; ")[0]
    return _cap(text)


def _cap(text: str) -> str:
    """A reason's words short enough for one table cell: a bracketed aside goes first, then the tail."""
    text = text.split(" (")[0] if len(text) > 64 else text
    return text if len(text) <= 64 else text[:61].rstrip() + "..."


def _part(kind: str, label: str, unit: str, found: int, judged: int, measured: int | None, reasons: Counter, family: str,
          looked_at: int | None = None, kind_name: str = "") -> dict:
    return {"kind": kind, "label": label, "unit": unit, "found": int(found), "judged": int(judged),
            "measured": None if measured is None else int(measured),
            **({"looked_at": int(looked_at)} if looked_at is not None else {}),
            "not_judged": [{"reason": r, "label": _cap(_label(r, family, kind_name)), "count": int(n)}
                           for r, n in reasons.most_common(MAX_REASONS) if n]}


def _statement_parts(rows: list[dict]) -> list[dict]:
    out = []
    for kind, label, kinds in (("reads", "Reads", ("read", "kind_unknown")), ("writes", "Writes", ("write",))):
        sel = [r for r in rows if r.get("kind") in kinds]
        if not sel:
            continue
        judged = [r for r in sel if r["state"] != "not_judged"]
        out.append(_part(kind, label, "statements", len(sel), len(judged), sum(1 for r in judged if r.get("measured")),
                         Counter(r.get("reason") or "" for r in sel if r["state"] == "not_judged"), "statements"))
    return out


def _advisor(run, d: Path | None) -> dict:
    adv = ((run.findings.get("advisor") or {}).get("engines") or {}).get(run.engine) if isinstance(run.findings.get("advisor"), dict) else None
    if not (adv or {}).get("table_suggestions") and d is not None:
        whole = _load(d / "advisor.json") or {}
        adv = ((whole.get("engines") or {}).get(run.engine) if isinstance(whole, dict) else None) or adv
    return adv if isinstance(adv, dict) else {}


def _index_part(run, d: Path | None) -> dict | None:
    adv = _advisor(run, d)
    s = adv.get("summary") or {}
    n = int(s.get("suggestions") or 0)
    if not n:
        return None
    states = s.get("states") or {}
    reasons: Counter = Counter()
    for k, v in (s.get("reasons") or {}).items():
        st, _, why = str(k).partition(":")
        if st == "not_judged":
            reasons[why] += int(v or 0)
    if not reasons:
        for x in adv.get("table_suggestions") or []:
            o = x.get("outcome") or {} if isinstance(x, dict) else {}
            if o.get("state") == "not_judged":
                reasons[o.get("reason") or "not_judged"] += 1
    judged = sum(int(states.get(k) or 0) for k in JUDGED)
    left = n - judged - sum(reasons.values())
    if left > 0:
        reasons["not_judged"] += left
    return _part("indexes", "Index suggestions", "suggestions", n, judged, None, reasons, "indexes")


def _loop_parts(runs) -> dict[str, dict]:
    """Loop patterns (N+1), each once, under the engine its statements run on: every engine's loops.json lists all of
    them, the other engine's marked other_engine_run."""
    names = {r.engine for r in runs}

    def rank(o: dict) -> int:
        st, why = o.get("state"), o.get("reason")
        return 0 if st in JUDGED else 2 if why == "other_engine_run" else 1

    best: dict[str, tuple[str, dict]] = {}
    for run in runs:
        for p in (run.loops or {}).get("patterns") or []:
            pid = p.get("id") or p.get("fingerprint")
            if not pid:
                continue
            o = p.get("outcome") or {}
            home = p.get("engine") if p.get("engine") in names else run.engine     # mixed: the engine that judged it
            if pid not in best or rank(o) < rank(best[pid][1]):
                best[pid] = (home, o)
    by: dict[str, dict] = {}
    for eng, o in best.values():
        b = by.setdefault(eng, {"found": 0, "judged": 0, "reasons": Counter()})
        b["found"] += 1
        if o.get("state") in JUDGED:
            b["judged"] += 1
        else:
            b["reasons"][o.get("reason") or "not_judged"] += 1
    return {e: _part("loops", "Loops (a query per item)", "loops", b["found"], b["judged"], None, b["reasons"], "loops")
            for e, b in by.items()}


def _kind_part(name: str, k: dict) -> dict | None:
    states = k.get("states") or {}
    found = int(k.get("findings") if k.get("findings") is not None else sum(int(v or 0) for v in states.values()))
    sites = int(k.get("sites") or 0)
    if not found and not sites and not k.get("not_looked_at"):
        return None
    reasons = Counter()
    for x in k.get("reasons") or []:
        if x.get("state") == "not_judged":
            reasons[x.get("reason") or "not_judged"] += int(x.get("findings") or 0)
    part = _part(name, k.get("label") or name, "findings", found, sum(int(states.get(s) or 0) for s in JUDGED), None, reasons,
                 "kind", looked_at=sites, kind_name=name)
    if k.get("not_looked_at"):
        part["not_looked_at"] = k["not_looked_at"]      # Kind.coverage: what the kind did not read, as counts
    return part


def _per_engine_kind(name: str) -> bool:
    try:
        from . import kinds
        return bool(getattr(kinds.get(name), "per_engine", False))
    except Exception:  # noqa: BLE001
        return False


def _shared_kinds(runs) -> list[dict]:
    """The kinds judged once per scan: from the engine that ran them; summed when each engine lists only its own
    (`elsewhere` counts the rest)."""
    out = []
    names: list[str] = []
    for run in runs:
        for n in (run.findings.get("kinds") or {}):
            if n not in names and not _per_engine_kind(n):
                names.append(n)
    for n in names:
        docs = [(run.findings.get("kinds") or {}).get(n) for run in runs]
        docs = [d for d in docs if isinstance(d, dict)]
        if not docs:
            continue
        if any(d.get("elsewhere") for d in docs):
            merged = {"label": docs[0].get("label"), "sites": max(int(d.get("sites") or 0) for d in docs),
                      "findings": sum(int(d.get("findings") or 0) for d in docs), "states": Counter(), "reasons": []}
            rs: Counter = Counter()
            for d in docs:
                merged["states"].update({k: int(v or 0) for k, v in (d.get("states") or {}).items()})
                for x in d.get("reasons") or []:
                    rs[(x.get("state"), x.get("reason"))] += int(x.get("findings") or 0)
            merged["reasons"] = [{"state": s, "reason": r, "findings": c} for (s, r), c in rs.items()]
            doc = merged
        else:
            doc = docs[0]
        p = _kind_part(n, doc)
        if p:
            out.append(p)
    return out


def _dir(top: Path, run, index: dict | None) -> Path:
    return Path(top) / run.directory if index else Path(top)


def engines(top: Path, runs, rows: list[dict], index: dict | None) -> list[dict]:
    """`engine_parts`: one group per engine the sites name (scanned or not), the sites of unknown engine, then the code."""
    from . import engines as engines_mod
    scanned = {r.engine: r for r in runs}
    status = {e.get("engine"): e.get("status") for e in (index or {}).get("engines") or [] if isinstance(e, dict)}
    loops = _loop_parts(runs)
    names = list(dict.fromkeys([r.engine for r in runs] + sorted({r["engine"] for r in rows if r["engine"] != "unknown"})))
    out = []
    for name in names:
        run = scanned.get(name)
        try:
            label = engines_mod.get(name).label
        except Exception:  # noqa: BLE001 -- an engine CodeCop has no sandbox for
            label = name
        parts = _statement_parts([r for r in rows if r["engine"] == name])
        if run is not None:
            for p in (_index_part(run, _dir(top, run, index)), loops.get(name)):
                if p:
                    parts.append(p)
            for n, k in (run.findings.get("kinds") or {}).items():
                if isinstance(k, dict) and _per_engine_kind(n):
                    p = _kind_part(n, k)
                    if p:
                        parts.append(p)
        if parts:
            out.append({"engine": name, "label": label, "scanned": run is not None,
                        "status": status.get(name) or ("ok" if run is not None else "not_scanned"), "parts": parts})
    unknown = _statement_parts([r for r in rows if r["engine"] == "unknown"])
    if unknown:
        out.append({"engine": "unknown", "label": "Engine not known", "scanned": False, "status": "not_scanned", "parts": unknown})
    code = _shared_kinds(runs)
    if code:
        out.append({"engine": "code", "label": "Code, every engine", "scanned": True, "status": "ok", "parts": code})
    return out


# --- what failed ----------------------------------------------------------------------------------------------------

def _stopped_why(d: Path) -> str:
    """Why the sandbox server stopped, as the bench recorded it when it restarted it (out of memory, exit code N)."""
    whys: Counter = Counter()
    for name in ("bench.json", "advisor_bench.json"):
        try:
            text = (d / name).read_text()
        except OSError:
            continue
        whys.update(w.strip() for w in STOPPED_WHY.findall(text))
    return whys.most_common(1)[0][0] if whys else ""


def _label_of(eng: str) -> str:
    try:
        from . import engines as engines_mod
        return engines_mod.get(eng).label
    except Exception:  # noqa: BLE001 -- an engine CodeCop has no sandbox for
        return eng


def _failed_stages(d: Path) -> list[dict]:
    """[{title, name, reason, cause}] of the stages that could not finish: stages.json, and incomplete.json for a stage
    stages.json lost (several stages share one name there). Item-level internal errors (one finding, one report section)
    are not stages: the report lists those apart."""
    out: list[dict] = []
    for s in (_load(d / "stages.json") or {}).get("stages") or []:
        if isinstance(s, dict) and s.get("state") == "could_not_finish":
            out.append({"title": s.get("title") or STAGE_TITLES.get(s.get("name"), s.get("name")), "name": s.get("name"),
                        "reason": str(s.get("reason") or ""), "cause": str(s.get("cause") or "")})
    titles = {x["title"] for x in out}
    from . import crashlog
    for i in crashlog.load(d):
        step = str(i.get("step") or "")
        if step in titles or not SANDBOX_TITLE.match(step):
            continue
        out.append({"title": step, "name": "bench", "reason": str(i.get("reason") or ""), "cause": ""})
    return out


def _engine_failures(run, d: Path, rows: list[dict], label: str) -> list[dict]:
    failed = _failed_stages(d)
    out = []
    sandbox = [s for s in failed if s["name"] in SANDBOX_STAGES or SANDBOX_TITLE.match(s["title"] or "")
               or "sandbox" in (s["cause"] or s["reason"]).lower()]
    if sandbox:
        bench = _load(d / "bench.json")
        why = _stopped_why(d)
        cause = next((s["cause"] for s in sandbox if s["cause"]), "")
        # the reason in words: why the server stopped when the bench saw it stop (out of memory), else what the stage said
        reason = why or (re.sub(r"^sandbox failed: ", "", cause, flags=re.I) if cause else "") or sandbox[0]["reason"] or "stopped"
        reason = re.sub(r"^stopped \(exit (\d+)\)$", r"exit code \1; the scan log says why", reason)     # a run from before `say`
        restarts = int(bench.get("sandbox_restarts") or 0) if isinstance(bench, dict) else 0
        not_measured = sum(1 for r in rows if r["state"] == "not_judged" and r.get("reason") in SANDBOX_REASONS)
        idx = sum(1 for x in _advisor(run, d).get("table_suggestions") or []
                  if isinstance(x, dict) and (x.get("outcome") or {}).get("reason") in SANDBOX_REASONS)
        out.append({"engine": run.engine, "engine_label": label, "what": "sandbox",
                    "stage": ", ".join(dict.fromkeys(s["title"] for s in sandbox)), "reason": reason,
                    "detail": "; ".join(dict.fromkeys(s["cause"] or s["reason"] for s in sandbox)),
                    **({"restarts": restarts} if restarts else {}),
                    "affected": {"count": not_measured, "unit": "statements not measured",
                                 **({"also": [{"count": idx, "unit": "index suggestions not measured"}]} if idx else {})},
                    "next_step": CONTINUE, "severity": "failed"})
    for s in failed:
        if s in sandbox:
            continue
        out.append({"engine": run.engine, "engine_label": label, "what": "stage", "stage": s["title"],
                    "reason": s["cause"] or s["reason"] or "stopped", "affected": None, "next_step": CONTINUE, "severity": "failed"})
    agent = sum(1 for r in rows if r["state"] == "not_judged" and r.get("reason") == "agent_failed")
    if agent:
        out.append({"engine": run.engine, "engine_label": label, "what": "agent", "stage": "rank", "reason": "agent call failed",
                    "affected": {"count": agent, "unit": "statements not judged"}, "next_step": CONTINUE, "severity": "failed"})
    return out


def failures(top: Path, index: dict | None, runs, rows: list[dict], budget_command: str = "") -> list[dict]:
    """What failed in this scan: per engine, then the run budget once; [] when every stage finished."""
    out: list[dict] = []
    status = {e.get("engine"): e for e in (index or {}).get("engines") or [] if isinstance(e, dict)}
    for run in runs:
        d = _dir(top, run, index)
        mine = [r for r in rows if r["engine"] == run.engine]
        found = _engine_failures(run, d, mine, _label_of(run.engine))
        e = status.get(run.engine) or {}
        if e.get("status") in ("failed", "incomplete") and not found:      # the engine's process died: nothing of it says why
            from . import crashlog
            why = next((i.get("reason") for i in crashlog.load(d) if i.get("step") == "scan"), "") or e.get("status")
            found.append({"engine": run.engine, "engine_label": _label_of(run.engine), "what": "engine", "stage": "scan",
                          "reason": str(why), "affected": {"count": sum(1 for r in mine if r["state"] == "not_judged"),
                                                           "unit": "statements not judged"},
                          "next_step": CONTINUE, "severity": "failed"})
        out += found
    budget = Counter(r["engine"] for r in rows if r["state"] == "not_judged" and r.get("reason") == "budget_reached")
    if budget:
        out.append({"engine": "", "engine_label": "", "what": "budget", "stage": "agent", "reason": "run budget reached",
                    "affected": {"count": sum(budget.values()), "unit": "statements not asked",
                                 "by_engine": {_label_of(e): n for e, n in budget.most_common()}},
                    "next_step": budget_command or "codecop scan --top-up --budget <usd>", "severity": "budget"})
    return out


def line(f: dict, counts: bool = True) -> str:
    """One failure in words: "ClickHouse sandbox failed (out of memory) in baseline pass: 512 statements not measured".
    counts=False: the head alone (report.html shows the counts apart)."""
    a = f.get("affected") or {}
    if f.get("what") == "budget":
        s = "Run budget reached"
    else:
        what = {"sandbox": "sandbox failed", "stage": "stage failed", "agent": "agent failed", "engine": "scan failed"}.get(f.get("what"), "failed")
        s = f"{f.get('engine_label') or f.get('engine')} {what} ({f.get('reason')})"
        if f.get("stage") and f.get("what") in ("sandbox", "stage", "engine"):
            s += f" in {f['stage']}"
    if not counts:
        return s
    if a.get("count"):
        s += f": {a['count']:,} {a.get('unit')}" + "".join(f", {x['count']:,} {x['unit']}" for x in a.get("also") or [])
    elif f.get("what") == "sandbox":
        s += ": no statement left unmeasured (a later stage measured them)"
    return s


def stages_said(cov: dict | None) -> set[str]:
    """The stage titles the failures name (report.html lists the other steps that could not finish apart)."""
    return {t.strip() for f in (cov or {}).get("failures") or [] if f.get("what") in ("sandbox", "stage")
            for t in str(f.get("stage") or "").split(", ") if t.strip()}


def lines(cov: dict | None) -> list[str]:
    """The failures of a coverage object as terminal lines, each with its next step; [] when none."""
    return [f"{line(f)}. Next: {f.get('next_step')}" for f in (cov or {}).get("failures") or []]


def text_lines(cov: dict | None) -> list[str]:
    """`codecop coverage`: per engine and part: found, judged, measured, the largest reasons."""
    groups = (cov or {}).get("engine_parts") or []
    if not groups:
        return []
    out = [f"{'by engine and part':<34}{'found':>8}{'judged':>8}{'measured':>10}  not judged, largest reasons"]
    for g in groups:
        out.append(f"{g['label']}" + ("" if g.get("scanned") else "  (not scanned)") + ("" if g.get("status") in ("ok", "not_scanned") else f"  ({g['status']})"))
        for p in g["parts"]:
            m = "-" if p.get("measured") is None else f"{p['measured']:,}"
            why = ", ".join(f"{x['label']} {x['count']:,}" for x in p["not_judged"][:3])
            out.append(f"  {p['label'][:30]:<32}{p['found']:>8,}{p['judged']:>8,}{m:>10}  {why}")
    return out


# --- report.html ------------------------------------------------------------------------------------------------------

def _e(x) -> str:
    from html import escape
    return escape(str(x if x is not None else ""))


_BANNER_CSS = ("<style>.cf{border:1px solid var(--bad);border-left:4px solid var(--bad);background:var(--bad-bg);border-radius:6px;"
               "padding:8px 12px;margin:12px 0;font-size:14px}.cf.budget{border-color:var(--warn);background:var(--warn-bg)}"
               ".cf p{margin:2px 0;overflow-wrap:anywhere}.cf b{color:var(--bad)}.cf.budget b{color:var(--warn)}"
               ".cf code{background:transparent;white-space:nowrap}.cf small{color:var(--muted)}</style>")


def html_banner(cov: dict | None) -> str:
    """The red box at the top of report.html: one line per failure, its next step. "" when nothing failed."""
    fs = (cov or {}).get("failures") or []
    if not fs:
        return ""
    hard = [f for f in fs if f.get("severity") != "budget"]
    soft = [f for f in fs if f.get("severity") == "budget"]

    def row(f: dict) -> str:
        a = f.get("affected") or {}
        head = line(f, counts=False)
        n = (f" &mdash; {a['count']:,} {_e(a.get('unit'))}" + "".join(f", {x['count']:,} {_e(x['unit'])}" for x in a.get("also") or [])
             if a.get("count") else " &mdash; no statement left unmeasured (a later stage measured them)" if f.get("what") == "sandbox" else "")
        by = a.get("by_engine") or {}
        extra = f" <small>({', '.join(f'{_e(k)} {v:,}' for k, v in by.items())})</small>" if len(by) > 1 else ""
        verb = "Top up" if f.get("severity") == "budget" else "Re-run measurements" if f.get("what") == "sandbox" else "Re-run"
        detail = (f" <small title='{_e(f.get('detail'))}'>(the server had been restarted {f['restarts']} time{'s' if f['restarts'] != 1 else ''} before)</small>"
                  if f.get("restarts") else "")
        return f"<p><b>{_e(head)}</b>{n}{extra}{detail}. {verb}: <code>{_e(f.get('next_step'))}</code></p>"
    out = _BANNER_CSS
    if hard:
        out += "<div class=cf role=alert>" + "".join(row(f) for f in hard) + "</div>"
    if soft:
        out += "<div class='cf budget'>" + "".join(row(f) for f in soft) + "</div>"
    return out


_PARTS_CSS = ("<style>.ce summary{color:var(--ink);display:flex;flex-wrap:wrap;gap:4px 14px;align-items:baseline}"
              ".ce summary .k{color:var(--accent)}.ce .eg{white-space:nowrap}.ce .eg b{font-variant-numeric:tabular-nums}"
              ".ce .bad{color:var(--bad)}.ce table{table-layout:fixed}.ce td{overflow-wrap:anywhere}"
              ".ce td.why{font-size:12.5px;color:var(--muted)}.ce tr.g td{background:var(--bg);font-weight:600;font-size:13px}"
              ".ce .track{display:inline-block;vertical-align:middle;width:56px;height:8px;margin-right:6px}</style>")


def html_engines(cov: dict | None) -> str:
    """The coverage per engine and part: one line (each engine's judged of found), the table on demand. "" without it."""
    groups = (cov or {}).get("engine_parts") or []
    if not groups:
        return ""
    failed = {f.get("engine") for f in (cov or {}).get("failures") or [] if f.get("severity") != "budget"}

    def one(g: dict) -> str:
        st = [p for p in g["parts"] if p["kind"] in ("reads", "writes")] or g["parts"]
        unit = "statements" if st[0]["kind"] in ("reads", "writes") else "findings"
        found, judged = sum(p["found"] for p in st), sum(p["judged"] for p in st)
        bad = " <span class=bad>failed</span>" if g["engine"] in failed else "" if g.get("scanned") else " <span class=muted>not scanned</span>"
        return f"<span class=eg>{_e(g['label'])}{bad}: <b>{judged:,}</b> of <b>{found:,}</b> {unit} judged</span>"

    rows = []
    for g in groups:
        note = " &middot; failed, see above" if g["engine"] in failed else "" if g.get("scanned") else " &middot; not scanned"
        rows.append(f"<tr class=g><td colspan=5>{_e(g['label'])}<span class=muted>{note}</span></td></tr>")
        for p in g["parts"]:
            share = round(100 * p["judged"] / p["found"]) if p["found"] else 0
            m = "&ndash;" if p.get("measured") is None else f"{p['measured']:,}"
            look = f" <span class=muted>of {p['looked_at']:,} sites</span>" if p.get("looked_at") else ""
            why = " &middot; ".join(f"{_e(x['label'])} <b>{x['count']:,}</b>" for x in p["not_judged"][:3])
            if p.get("not_looked_at"):
                why = " &middot; ".join(x for x in (why, _e(p["not_looked_at"])) if x)
            more = len(p["not_judged"]) - 3
            rows.append(f"<tr><td>{_e(p['label'])}</td><td class=num>{p['found']:,} {_e(p['unit'])}{look}</td>"
                        f"<td class=num><span class=track><span class='fill win' style='width:{share}%;display:block'></span></span>{p['judged']:,}</td>"
                        f"<td class=num>{m}</td><td class=why>{why}{f' &middot; +{more} more' if more > 0 else ''}</td></tr>")
    return (_PARTS_CSS + "<details class=ce><summary><span class=k>By engine and part</span>" + "".join(one(g) for g in groups)
            + "</summary><div class=wrap><table><colgroup><col style='width:19%'><col style='width:17%'><col style='width:13%'>"
            "<col style='width:9%'><col></colgroup><tr><th>Part</th><th class=num>Found</th><th class=num>Judged</th>"
            "<th class=num>Measured</th><th>Not judged, largest reasons</th></tr>" + "".join(rows) + "</table></div></details>")
