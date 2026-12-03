"""Running the kinds of finding: discover into the inventory, rules, the agent's questions under the one run budget,
the sandbox verifier, and the merge into findings.json. One stage file per kind: `<out>/kinds/<name>.json`."""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from . import QUERY, STATES, Context, ContractError, all_kinds, finding, get, handoff_text, outcome, site_id
from .. import crashlog

DIR = "kinds"
# the fields discovery adds to a kind's site from the shared trace (origins.annotate): entry points, request path, loops
TRACE_FIELDS = ("role", "role_basis", "origins", "origin_count", "origin_count_certain", "test_origin_count", "is_test",
                "loop_context", "loop_count", "loop_depth", "loop_summary", "in_loop", "loop_collection")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def stage_path(out_dir: Path, name: str) -> Path:
    return Path(out_dir) / DIR / f"{name}.json"


def load(out_dir: Path, name: str) -> dict | None:
    p = stage_path(out_dir, name)
    try:
        doc = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def save(out_dir: Path, name: str, doc: dict) -> None:
    p = stage_path(out_dir, name)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(doc, indent=1, ensure_ascii=False))


def selected_kinds(names: list[str] | None) -> list:
    """The registered kinds among `names` (None: every default-on, not hidden kind), in registry order."""
    if names is None:
        return [k for k in all_kinds() if k.default_on and not k.hidden]
    return [k for k in all_kinds() if k.name in names]


# --- discover ----------------------------------------------------------------------------------------------------------

def raw_sites(root: Path, by_lang: dict, names: list[str] | None, settings: dict | None = None, log=None) -> dict[str, list[dict]]:
    """Each selected kind's raw call sites ({file, line, language, symbol?, ...}), before the shared trace. A kind whose
    discover raises is reported and left out: one kind must not lose the inventory."""
    out: dict[str, list[dict]] = {}
    for k in selected_kinds(names):
        ctx = Context(root=root, out_dir=root, kind=k.name, settings=(settings or {}).get(k.name) or {}, by_lang=by_lang, log=log)
        try:
            sites = [s for s in k.discover(ctx) or [] if isinstance(s, dict) and s.get("file") and s.get("line")]
        except Exception as e:      # noqa: BLE001
            if log:
                log(f"kind {k.name}: discover stopped ({type(e).__name__}: {e})")
            sites = []
        for s in sites:
            s.setdefault("language", "")
            s.setdefault("symbol", "")
            s.setdefault("id", site_id(k.name, s["file"], s.get("symbol") or "", str(s.get("text") or s["line"])))
        out[k.name] = sites
    return out


def trace_proxies(raw: dict[str, list[dict]], is_test) -> list[dict]:
    """Stand-ins the shared trace (origins.annotate) can walk like query sites; their facts are copied back by
    `take_trace`. Each carries `_kind_site` (the raw site)."""
    proxies = []
    for sites in raw.values():
        for s in sites:
            proxies.append({"id": s["id"], "file": s["file"], "line": int(s["line"]), "end_line": int(s.get("end_line") or s["line"]),
                            "language": s.get("language") or "", "symbol": s.get("symbol") or "", "kind": "call",
                            "is_test": bool(s.get("is_test", is_test(s["file"]))), "_kind_site": s})
    return proxies


def take_trace(proxies: list[dict]) -> None:
    for p in proxies:
        s = p["_kind_site"]
        for k in TRACE_FIELDS:
            if k in p:
                s[k] = p[k]


def inventory_section(raw: dict[str, list[dict]]) -> dict:
    """`inventory.kinds`: per kind {schema_version, sites[], summary{sites, by_language, by_role, on_request_path, in_loop}}."""
    out = {}
    for name, sites in raw.items():
        live = [s for s in sites if not s.get("is_test")]
        out[name] = {"schema_version": 1, "sites": sites,
                     "summary": {"sites": len(sites), "tests": len(sites) - len(live),
                                 "by_language": dict(Counter(s.get("language") or "unknown" for s in sites).most_common()),
                                 "by_role": dict(Counter(s.get("role") or "unknown" for s in sites).most_common()),
                                 "on_request_path": sum(1 for s in live if any((o or {}).get("kind") == "http" for o in s.get("origins") or [])),
                                 "in_loop": sum(1 for s in live if s.get("loop_count"))}}
    return out


# --- rules, questions, ask, verify ---------------------------------------------------------------------------------------

def context(root: Path, out_dir: Path, name: str, *, inventory: dict | None, settings: dict | None = None, run=None, verdicts=None,
            no_agent: bool = False, fresh=False, log=None) -> Context:
    return Context(root=root, out_dir=out_dir, kind=name, settings=(settings or {}).get(name) or {}, inventory=inventory, run=run,
                   verdicts=verdicts, no_agent=no_agent, fresh=fresh, log=log)


def candidates(k, ctx: Context) -> list[dict]:
    """The kind's rule pass over its inventory sites (cheap, no agent). Each candidate keeps its site's trace facts."""
    sites = ctx.sites()
    by_id = {s.get("id"): s for s in sites}
    out = []
    for c in k.rules(ctx, sites) or []:
        if not isinstance(c, dict) or not c.get("id"):
            continue
        s = by_id.get(c["id"]) or {}
        for f in ("file", "line", "symbol", "role", "origins", "loop_summary"):
            if f not in c and f in s:
                c[f] = s[f]
        out.append(c)
    return out


def queue_items(root: Path, out_dir: Path, inventory: dict | None, names: list[str], settings: dict | None = None, verdicts=None,
                fresh=False, log=None) -> list[dict]:
    """The budget items of every selected kind (its `questions` hook over its rule candidates), for the one plan."""
    items = []
    for k in selected_kinds(names):
        ctx = context(root, out_dir, k.name, inventory=inventory, settings=settings, verdicts=verdicts, fresh=fresh, log=log)
        try:
            cands = candidates(k, ctx)
            for it in k.questions(ctx, cands) or []:
                if isinstance(it, dict) and it.get("kind") == k.queue_kind:
                    items.append(it)
        except Exception as e:      # noqa: BLE001
            if log:
                log(f"kind {k.name}: questions stopped ({type(e).__name__}: {e})")
    return items


def run_kind(k, ctx: Context, chosen: set[str] | None = None, runner=None) -> dict:
    """One kind's stage: rules, the agent for the chosen items (through the run budget), the verifier. Writes and returns
    `<out>/kinds/<name>.json`: {schema_version, kind, generated_at, sites, candidates, asked, findings, summary}."""
    cands = candidates(k, ctx)
    asked = 0
    if runner is not None and not ctx.no_agent:
        # what the plan chose (over budget), else every item the kind's questions name: only those are asked
        refs = chosen if chosen is not None else {it.get("ref") for it in k.questions(ctx, cands) or [] if isinstance(it, dict)}
        mine = [c for c in cands if c["id"] in refs]
        if mine:
            if ctx.run is not None:
                runner = ctx.run.wrap(runner)
                ctx.run.tell(k.queue_kind, len(mine))
            try:
                k.ask(ctx, mine, runner)
                asked = len(mine)
            except Exception as e:      # noqa: BLE001 -- a budget stop or a failed call: what was answered is kept
                ctx.say(f"kind {k.name}: the agent step stopped ({type(e).__name__}: {e})")
    found = []
    sites = {s.get("id"): s for s in ctx.sites()}
    try:
        verified = list(k.verify(ctx, cands) or [])
    except Exception as e:      # noqa: BLE001 -- one candidate must not lose the kind: each is verified alone
        if crashlog._exit(e):
            raise
        crashlog.record(ctx.out_dir, f"kind {k.name}: verify (each candidate is tried alone)", e)
        verified = []
        good, bad = crashlog.isolate(f"kind {k.name}", lambda one: verified.extend(k.verify(ctx, one) or []), cands,
                                     lambda c: c.get("id"), ctx.out_dir)
        verified += [internal_error_finding(k.name, c, fid) for c, fid in bad]
    for f in verified:
        try:
            check(f, k.name)
            site = sites.get(f["id"])
            if site is not None and (f.get("origin") or {}).get("kind") in (None, "unknown"):
                f["origin"] = origin_of(site)
        except Exception as e:      # noqa: BLE001
            f = internal_error_finding(k.name, f, crashlog.fault(f"kind {k.name} {f.get('id') if isinstance(f, dict) else f}", e, ctx.out_dir))
        found.append(f)
    found = with_heat(found, ctx)
    doc = {"schema_version": 1, "kind": k.name, "generated_at": now(), "sites": len(ctx.sites()),
           "candidates": [{kk: v for kk, v in c.items() if kk not in ("origins",)} for c in cands], "asked": asked,
           "findings": found, "summary": summary(found, len(ctx.sites()))}
    save(ctx.out_dir, k.name, doc)
    if k.name == "regex":
        from .. import testdata
        testdata.save_regex_inputs(ctx.out_dir, doc)       # saved test data, kind regex_inputs: what the inputs were
    return doc


def internal_error_finding(kind: str, item, fid: str) -> dict:
    """A candidate or finding CodeCop itself failed on: could not be judged, internal error <id> (errors.log)."""
    item = item if isinstance(item, dict) else {}
    site = item.get("site") if isinstance(item.get("site"), dict) else item
    return finding(kind, id=str(item.get("id") or f"internal-{fid}"), title=str(item.get("title") or item.get("symbol") or "")[:200],
                   site={k: site.get(k) for k in ("file", "line", "symbol") if isinstance(site.get(k), (str, int))},
                   outcome=outcome(kind, "not_judged", "internal_error", source="run", evidence={"error_id": fid}),
                   summary=f"could not be judged: internal error {fid}")


def with_heat(found: list[dict], ctx: Context) -> list[dict]:
    """The kind's findings with `heat` (heat.py: how hot the code path is) in rank order: proven gain first, then heat x
    gain. Heat never loses a finding: on any error the findings are returned as they were."""
    try:
        from .. import heat
        facts = heat.load(ctx.out_dir, root=ctx.root, config=heat.config_of(ctx.root), inventory=ctx.inventory, verdicts=ctx.verdicts)
        return heat.annotate(found, facts)
    except Exception as e:      # noqa: BLE001
        ctx.say(f"heat: not worked out ({type(e).__name__}: {e})")
        return found


def origin_of(site: dict) -> dict:
    """A finding's `origin` (the query findings' shape) from its call site's shared trace: role, the nearest entry point's
    kind, the entry points, whether the path was traced without a guess, and whether it runs in a loop."""
    origins = [o for o in site.get("origins") or [] if isinstance(o, dict)]
    first = origins[0] if origins else {}
    loop = site.get("loop_summary") or {}
    return {"role": site.get("role") or "unknown", "kind": first.get("kind") or "unknown",
            "entry_points": [{k: o.get(k) for k in ("kind", "name", "file", "line", "hops")} for o in origins][:5],
            "verified": bool(origins) and all(o.get("verified", True) for o in origins[:1]),
            "frequency": {"trigger": first.get("kind") or "unknown", "every_seconds": 0, "in_loop": bool(loop), "cache_seconds": 0, "note": ""},
            **({"loop": {k: loop.get(k) for k in ("kind", "file", "line", "hop")}} if loop else {})}


def check(f: dict, kind: str) -> None:
    """The contract a finding must meet before it leaves the kind (docs/kinds.md)."""
    if f.get("kind") != kind:
        raise ContractError(f"a {kind} finding must say kind {kind!r}")
    o = f.get("outcome") or {}
    if o.get("state") not in STATES:
        raise ContractError(f"{kind} finding {f.get('id')}: outcome.state must be one of {', '.join(STATES)}")
    if not f.get("id"):
        raise ContractError(f"{kind} finding: id (the call site's stable id) is required")


def summary(found: list[dict], sites: int) -> dict:
    states = Counter((f.get("outcome") or {}).get("state") for f in found)
    return {"sites": sites, "findings": len(found), "states": {s: states.get(s, 0) for s in STATES},
            # a correctness harm counts only for a finding that shows it (fixed, or needs another fix); one never judged
            # or with nothing to gain is "unconfirmed", so "N wrong results" never counts findings nobody judged
            "harm": dict(Counter((f.get("harm") or "speed") if (f.get("harm") or "speed") == "speed"
                                 or (f.get("outcome") or {}).get("state") in ("fixed", "blocked") else "unconfirmed" for f in found)),
            "reasons": [{"state": s, "reason": r, "findings": n} for (s, r), n in
                        Counter(((f.get("outcome") or {}).get("state"), (f.get("outcome") or {}).get("reason")) for f in found).most_common()]}


# --- the merge into findings.json ---------------------------------------------------------------------------------------

def merge(data: dict, out_dir: Path, names: list[str] | None = None, heat_facts=None) -> dict:
    """findings.json with every kind stage file's findings appended (ids R-001 by the kind's prefix) and `kinds`: per kind
    {label, sites, findings, states, harm, reasons}. The query findings and the query roll-up (`outcomes`) are untouched.
    `heat_facts` (heat.Facts): heat worked out again from what is known now (codecop.toml overrides, imported counts, the
    pulled workload), every kind re-ranked by it; the query findings get `heat` from their measured executions, order kept."""
    out = dict(data)
    out.setdefault("findings", [])
    section = {}
    for k in all_kinds():
        if names is not None and k.name not in names:
            continue
        doc = load(out_dir, k.name)
        if doc is None:
            continue
        found = []
        for i, f in enumerate(doc.get("findings") or [], 1):
            try:
                check(f, k.name)
                summary([f], 0)
            except Exception as e:      # noqa: BLE001 -- a malformed finding is that finding's internal error, not the report's
                f = internal_error_finding(k.name, f, crashlog.fault(f"report: {k.name} finding {i}", e, out_dir))
            found.append({**f, "finding": f.get("finding") or f"{k.prefix}-{i:03d}", "kind": k.name})
        out["findings"] = [f for f in out["findings"] if (f.get("kind") or QUERY) != k.name] + found
        section[k.name] = {"label": k.label, **summary(found, int(doc.get("sites") or 0))}
    if section:
        out["kinds"] = section
    if heat_facts is not None:
        from .. import heat
        try:
            out = heat.apply_to_report(out, heat_facts)
        except Exception:       # noqa: BLE001 -- heat must never lose the report
            pass
    return out


def report_html(out_dir: Path, data: dict, root: Path | None = None) -> str:
    """report.html's sections of the other kinds: each kind's own `report_html`, else a generic table. A section that
    fails is left out (an internal error in errors.log), never the report."""
    parts = []
    for name, meta in (data.get("kinds") or {}).items():
        parts.append(crashlog.guard(f"report: {name} section", lambda n=name, m=meta: _kind_html(out_dir, data, root, n, m), "", out_dir))
    return "".join(parts)


def _kind_html(out_dir: Path, data: dict, root: Path | None, name: str, meta: dict) -> str:
    from ..report import e
    parts = []
    k = get(name)
    found = [f for f in data.get("findings") or [] if f.get("kind") == name]
    custom = ""
    if k is not None:
        try:
            custom = k.report_html(context(root or out_dir, out_dir, name, inventory=None), found) or ""
        except Exception:       # noqa: BLE001
            custom = ""
    if custom:
        parts.append(custom)
        heated = [f for f in found if (f.get("heat") or {}).get("words")]
        if heated:      # the kind's own section is kept; how often each finding runs is listed under it, in rank order
            parts.append(f"<h3>{e(meta.get('label') or name)}: how often each runs</h3><table><tr><th>finding</th><th>where</th>"
                         "<th>state</th><th>heat</th><th>basis</th></tr>" + "".join(
                             f"<tr><td>{e(f.get('finding'))}</td><td>{e((f.get('site') or {}).get('file'))}:{e((f.get('site') or {}).get('line'))}</td>"
                             f"<td>{e((f.get('outcome') or {}).get('state'))}</td><td>{e(f['heat'].get('level'))} "
                             f"({e(f['heat'].get('source'))}, {e(f['heat'].get('confidence'))})</td><td>{e(f['heat']['words'])}</td></tr>"
                             for f in heated) + "</table>")
        return "".join(parts)
    rows = "".join(f"<tr><td>{e(f.get('finding'))}</td><td>{e((f.get('site') or {}).get('file'))}:{e((f.get('site') or {}).get('line'))}</td>"
                   f"<td>{e(f.get('title'))}</td><td>{e((f.get('outcome') or {}).get('state'))}</td>"
                   f"<td>{e(((f.get('heat') or {}).get('words')) or '')}</td><td><pre>{e(handoff_text(f))}</pre></td></tr>"
                   for f in found)
    parts.append(f"<h2>{e(meta.get('label') or name)}</h2><p class=muted>{meta.get('sites', 0)} call sites, {meta.get('findings', 0)} findings</p>"
                 f"<table><tr><th>finding</th><th>where</th><th>what</th><th>state</th><th>how often it runs</th><th>proof and hand-off</th></tr>"
                 f"{rows}</table>")
    return "".join(parts)
