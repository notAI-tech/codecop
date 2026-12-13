"""Running the kinds of finding: discover into the inventory, rules, the agent's questions under the one run budget,
the sandbox verifier, and the merge into findings.json. One stage file per kind: `<out>/kinds/<name>.json`."""

from __future__ import annotations

import json
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from . import QUERY, STATES, Context, ContractError, all_kinds, family_of, finding, get, handoff_text, is_bug, is_scale, outcome, site_id
from .. import crashlog, sharedkinds
from ..fixgroups import plural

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
        began = time.monotonic()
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
        if log and time.monotonic() - began >= 5:      # where discover's time goes on a large repository
            log(f"{k.name}: {len(sites)} call sites ({time.monotonic() - began:.0f} s)")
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
    from .. import changed      # a --changed-since scan: what cites a file the change can reach (changed.kind_candidates)
    out = changed.kind_candidates(k.name, out)
    from .. import hunt         # the hunt's leads a verifier of this kind can measure (hunt.py): tagged or built, measured first
    return hunt.candidates(k, ctx, out)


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
    from .. import livescan     # the scan page: each step of the kind is a pass (find, ask, verify)
    livescan.kind_step_started(k.name, "find")
    try:
        cands = candidates(k, ctx)
    finally:
        livescan.kind_step_finished(k.name, "find", {"found": len(locals().get("cands") or [])})
    asked = 0
    if runner is not None and not ctx.no_agent:
        # what the plan chose (over budget), else every item the kind's questions name: only those are asked
        refs = chosen if chosen is not None else {it.get("ref") for it in k.questions(ctx, cands) or [] if isinstance(it, dict)}
        mine = [c for c in cands if c["id"] in refs]
        if mine:
            if ctx.run is not None:
                runner = ctx.run.wrap(runner)
                ctx.run.tell(k.queue_kind, len(mine))
            livescan.kind_step_started(k.name, "ask", total=len(mine))
            try:
                k.ask(ctx, mine, runner)
                asked = len(mine)
            except Exception as e:      # noqa: BLE001 -- a budget stop or a failed call: what was answered is kept
                ctx.say(f"kind {k.name}: the agent step stopped ({type(e).__name__}: {e})")
            finally:
                livescan.kind_step_finished(k.name, "ask", {"asked": asked})
    found = []
    sites = {s.get("id"): s for s in ctx.sites()}
    leads = {c["id"]: c["hunt"] for c in cands if c.get("hunt")}
    livescan.kind_step_started(k.name, "verify", total=len(cands))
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
    finally:
        livescan.kind_step_finished(k.name, "verify", {"findings": len(locals().get("verified") or [])})
    for f in verified:
        try:
            check(f, k.name)
            site = sites.get(f["id"])
            if site is not None and (f.get("origin") or {}).get("kind") in (None, "unknown"):
                f["origin"] = origin_of(site)
            if f["id"] in leads:
                f["hunt"] = leads[f["id"]]      # the hunt's lead it measured (the finding's state is the verifier's)
        except Exception as e:      # noqa: BLE001
            f = internal_error_finding(k.name, f, crashlog.fault(f"kind {k.name} {f.get('id') if isinstance(f, dict) else f}", e, ctx.out_dir))
        found.append(f)
    found = with_heat(found, ctx)
    found = with_worth(k, found, ctx)
    found = with_recheck(k, found, ctx, runner)
    n_sites = len(cands) if getattr(k, "scoped_sites", False) else len(ctx.sites())     # the scope, the same as its coverage
    if callable(getattr(k, "counted_sites", None)):     # a kind that counts only what it judges (its coverage says the rest)
        n_sites = k.counted_sites(ctx, ctx.sites())
    doc = {"schema_version": 1, "kind": k.name, "generated_at": now(), "sites": n_sites, "unit": getattr(k, "unit", "call site"),
           "candidates": [{kk: v for kk, v in c.items() if kk not in ("origins",)} for c in cands], "asked": asked,
           "findings": found, "summary": {**summary(found, n_sites), "unit": doc_unit(k)}}
    try:        # what the kind did not look at (Kind.coverage): never the kind's findings
        cov = k.coverage(ctx, ctx.sites())
    except Exception as e:      # noqa: BLE001
        ctx.say(f"kind {k.name}: coverage stopped ({type(e).__name__}: {e})")
        cov = None
    if isinstance(cov, dict) and cov.get("line"):
        doc["coverage"] = cov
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


def with_worth(k, found: list[dict], ctx: Context) -> list[dict]:
    """A kind that rates worth (`Kind.worth`, docs/kinds.md "Worth") sets each finding's `worth` once heat is known; the
    findings are ranked again, a lower-value one after the others. A kind without it, or an error: unchanged (all high)."""
    if not callable(getattr(k, "worth", None)):
        return found
    try:
        k.worth(ctx, found)
        from .. import heat
        return sorted(found, key=heat.rank_key)
    except Exception as e:      # noqa: BLE001 -- worth only orders findings
        ctx.say(f"kind {k.name}: worth not worked out ({type(e).__name__}: {e})")
        return found


def with_recheck(k, found: list[dict], ctx: Context, runner=None) -> list[dict]:
    """A kind that has the agent check its shown findings again (`Kind.recheck`, after worth: it reads the rank) moves the
    ones it refutes down; through the run budget like its questions. A kind without it, or an error: unchanged."""
    if not callable(getattr(k, "recheck", None)):
        return found
    try:
        if runner is not None and ctx.run is not None:
            runner = ctx.run.wrap(runner)
        k.recheck(ctx, found, None if ctx.no_agent else runner)
        from .. import heat
        return sorted(found, key=heat.rank_key)
    except Exception as e:      # noqa: BLE001 -- the check only ranks findings
        ctx.say(f"kind {k.name}: check of shown findings stopped ({type(e).__name__}: {e})")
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


def doc_unit(k) -> str:
    return getattr(k, "unit", "") or "call site"


def summary(found: list[dict], sites: int) -> dict:
    states = Counter((f.get("outcome") or {}).get("state") for f in found)
    from .. import precision
    return {"sites": sites, "findings": len(found), "states": {s: states.get(s, 0) for s in STATES},
            # measured with the same results at a size nobody stated: shown as "Possible fix", counted in not_judged above
            "possible": sum(1 for f in found if precision.is_possible(f.get("outcome"))),
            # a blocking call in async code at an assumed duration: "Good practice", counted in not_judged above
            "good_practice": sum(1 for f in found if precision.is_good_practice(f.get("outcome"))),
            # rated lower value by the kind (`worth.level` low): still findings, counted in states above, listed last
            "lower_value": sum(1 for f in found if (f.get("worth") or {}).get("level") == "low"),
            # rated medium by the kind (`worth.level` medium): shown, with a named doubt and what to check before fixing
            "may_be_wrong": sum(1 for f in found if (f.get("worth") or {}).get("level") == "medium"),
            # a correctness harm counts only for a finding that shows it (fixed, or needs another fix); one never judged
            # or with nothing to gain is "unconfirmed", so "N wrong results" never counts findings nobody judged
            "harm": dict(Counter((f.get("harm") or "speed") if (f.get("harm") or "speed") == "speed"
                                 or (f.get("outcome") or {}).get("state") in ("fixed", "blocked")
                                 or ((f.get("outcome") or {}).get("evidence") or {}).get("guard")      # a wait the harness watched: a flag that shows it
                                 else "unconfirmed" for f in found)),
            # shown correctness harms by label (rule first, then kind): a wrong result, or an error past a size
            "bugs": sum(1 for f in found if is_bug(f)), "scale": sum(1 for f in found if is_scale(f)),
            # the shown correctness harms not counted as failing at scale, by what they are (kinds.family_of): a kind's own
            # (a transaction's race) or another family it files (a logic bug)
            "wrong_by": dict(Counter(family_of(f) for f in found if f.get("harm") in ("correctness", "both") and not is_scale(f)
                                     and ((f.get("outcome") or {}).get("state") in ("fixed", "blocked")
                                          or ((f.get("outcome") or {}).get("evidence") or {}).get("guard")))),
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
        from .. import scanparts    # a stage that holds both parts' findings (transaction): only the parts shown
        items = scanparts.keep(out_dir, k.name, doc.get("findings") or [])
        if k.name == "loop":        # an older stage file: its event-loop flags one per file, as a scan writes them now
            from .loop import measure as loop_measure, wide
            fresh = [f for f in items if isinstance(f, dict) and (f.get("outcome") or {}).get("reason") == wide.FLAG
                     and "by_file" not in (f.get("loop") or {})]
            if fresh:
                items = crashlog.guard("report: loop flags by file", lambda: wide.by_file(items, loop_measure.LOOP_SETTINGS["flag_sites_max"]), items, out_dir)
        for i, f in enumerate(items, 1):
            try:
                check(f, k.name)
                summary([f], 0)
            except Exception as e:      # noqa: BLE001 -- a malformed finding is that finding's internal error, not the report's
                f = internal_error_finding(k.name, f, crashlog.fault(f"report: {k.name} finding {i}", e, out_dir))
            found.append({**f, "finding": f.get("finding") or f"{k.prefix}-{i:03d}", "kind": k.name})
        elsewhere = {}
        shared = doc.get(sharedkinds.SHARED)
        if isinstance(shared, dict) and shared.get("engines"):
            # run once for every engine of the scan (sharedkinds.py): listed, reviewed and counted by its home engine only;
            # the others are dropped after heat numbers them, so a finding keeps its id in every engine's report
            me = sharedkinds.engine_of(data, out_dir)
            if me in shared["engines"]:
                for f in found:
                    where = sharedkinds.home(f, shared)
                    if where != me:
                        elsewhere[where] = elsewhere.get(where, 0) + 1
                        f[_AWAY] = where
        _win_rules(found, out_dir)
        for f in found:     # a stage file written before kinds.outcome refused it: a claim is never "Problem found, no fix yet"
            o = f.get("outcome") or {}
            if o.get("state") == "blocked" and o.get("from") == "claimed":
                f["outcome"] = {**o, "state": "not_judged"}
        from .. import precision
        for f in found:         # a possible fix says its measured threshold and the size question in one line
            words = precision.possible_words(f)
            if words:
                f["possible"] = words
            words = precision.good_practice_words(f)
            if words:
                f["good_practice"] = words
        out["findings"] = [f for f in out["findings"] if (f.get("kind") or QUERY) != k.name] + found
        section[k.name] = {"label": k.label, **summary([f for f in found if _AWAY not in f], int(doc.get("sites") or 0)),
                           "unit": doc.get("unit") or doc_unit(k),
                           **({"elsewhere": elsewhere} if elsewhere else {}),
                           **({"not_looked_at": doc["coverage"]["line"]} if (doc.get("coverage") or {}).get("line") else {})}
        if callable(getattr(k, "section", None)):      # a kind that lists hints, not findings (kinds/smaller): its list
            section[k.name].update(crashlog.guard(f"report: {k.name} list", lambda k=k, doc=doc: k.section(out_dir, doc), {}, out_dir))
    if "rls" in section:
        from .. import precision
        try:        # a policy's index a proven statement finding proposes too is one fix
            if precision.same_index(out["findings"]):
                rl = [f for f in out["findings"] if f.get("kind") == "rls" and _AWAY not in f]
                section["rls"] = {**section["rls"], **summary(rl, int(section["rls"].get("sites") or 0))}
        except Exception as e:      # noqa: BLE001 -- never the report
            crashlog.record(out_dir, "report: same index", e)
    if section:
        out["kinds"] = section
    if heat_facts is not None:
        from .. import heat
        try:
            out = heat.apply_to_report(out, heat_facts)
        except Exception:       # noqa: BLE001 -- heat must never lose the report
            pass
    if any(_AWAY in f for f in out["findings"]):
        out["findings"] = [f for f in out["findings"] if _AWAY not in f]      # another engine's report lists them
        by_kind = (out.get("heat") or {}).get("by_kind")
        if isinstance(by_kind, dict):
            from .. import heat
            for name in [n for n in by_kind if section.get(n, {}).get("elsewhere")]:
                by_kind[name] = heat.summary([f for f in out["findings"] if f.get("kind") == name])
    from .. import scanparts
    parts = scanparts.block(out_dir, out, (out.get("agent_budget") or {}).get("spent_by_step"))
    if parts:
        out["parts"] = parts        # which parts ran, came from an earlier scan or were not run (scanparts.py)
    return out


_AWAY = "_reported_by"      # merge's own mark: a shared kind's finding another engine's report lists (sharedkinds.home)


def _win_rules(found: list[dict], out_dir: Path) -> None:
    """The rules every Fixed finding must pass (winrules.py), on stage files written before a kind applied them itself."""
    from .. import precision
    if not any((f.get("outcome") or {}).get("state") == "fixed" or precision.good_practice_outcome(f) for f in found if isinstance(f, dict)):
        return
    from .. import winrules, writecost
    from .calls import measure as calls_measure
    inv = None
    if any(f.get("kind") == "dbshape" for f in found):
        try:
            inv = json.loads((Path(out_dir) / "inventory.json").read_text())
        except (OSError, ValueError):
            inv = None
    try:
        winrules.apply_kinds(found, {"loop_max_rise": calls_measure.settings_of(None)["loop_max_rise"],
                                     "insert_cost_max_time_ratio": writecost.settings_of(None)["insert_cost_max_time_ratio"]}, inv)
    except Exception as e:      # noqa: BLE001 -- the rules must never lose the report
        crashlog.record(out_dir, "report: win rules", e)


def report_html(out_dir: Path, data: dict, root: Path | None = None) -> str:
    """report.html's sections of the other kinds: each kind's own `report_html`, else a generic table. A section that
    fails is left out (an internal error in errors.log), never the report."""
    from .. import scanparts
    parts = [scanparts.html(data.get("parts"))]
    for name, meta in (data.get("kinds") or {}).items():
        parts.append(crashlog.guard(f"report: {name} section", lambda n=name, m=meta: _kind_html(out_dir, data, root, n, m), "", out_dir))
    return "".join(parts)


def _kind_html(out_dir: Path, data: dict, root: Path | None, name: str, meta: dict) -> str:
    from ..report import e
    parts = []
    k = get(name)
    found = [f for f in data.get("findings") or [] if f.get("kind") == name]
    # measured, the review did not reach it: not a finding (showgate.py); one count line, the items on demand
    pending = [f for f in found if (f.get("outcome") or {}).get("reason") == "measured_not_reviewed"]
    found = [f for f in found if f not in pending]
    later = []
    if pending:
        later.append(f"<details><summary>{e(meta.get('label') or name)}: {len(pending)} measured, not reviewed yet: the review "
                     "did not reach them; not findings, not counted</summary><table><tr><th>finding</th><th>where</th><th>what</th></tr>"
                     + "".join(f"<tr><td>{e(f.get('finding'))}</td><td>{e((f.get('site') or {}).get('file'))}:"
                               f"{e((f.get('site') or {}).get('line'))}</td><td>{e(f.get('title'))}</td></tr>" for f in pending)
                     + "</table></details>")
    custom = ""
    if k is not None:
        try:
            custom = k.report_html(context(root or out_dir, out_dir, name, inventory=None), found) or ""
        except Exception:       # noqa: BLE001
            custom = ""
    if custom:
        parts.append(custom)
        heated = [f for f in found if (f.get("heat") or {}).get("words")] if not getattr(k, "report_has_heat", False) else []
        if heated:      # the kind's own section is kept; how often each finding runs is listed under it, in rank order
            parts.append(f"<h3>{e(meta.get('label') or name)}: how often each runs</h3><table><tr><th>finding</th><th>where</th>"
                         "<th>state</th><th>heat</th><th>basis</th></tr>" + "".join(
                             f"<tr><td>{e(f.get('finding'))}</td><td>{e((f.get('site') or {}).get('file'))}:{e((f.get('site') or {}).get('line'))}</td>"
                             f"<td>{e((f.get('outcome') or {}).get('state'))}</td><td>{e(f['heat'].get('level'))} "
                             f"({e(f['heat'].get('source'))}, {e(f['heat'].get('confidence'))})</td><td>{e(f['heat']['words'])}</td></tr>"
                             for f in heated) + "</table>")
        return "".join(parts + later)
    rows = "".join(f"<tr><td>{e(f.get('finding'))}</td><td>{e((f.get('site') or {}).get('file'))}:{e((f.get('site') or {}).get('line'))}</td>"
                   f"<td>{e(f.get('title'))}</td><td>{e((f.get('outcome') or {}).get('state'))}</td>"
                   f"<td>{e(((f.get('heat') or {}).get('words')) or '')}</td><td><pre>{e(k.handoff(f) if k is not None else handoff_text(f))}</pre></td></tr>"
                   for f in found)
    parts.append(f"<h2>{e(meta.get('label') or name)}</h2><p class=muted>{plural(meta.get('sites', 0), meta.get('unit') or 'call site')}, {plural(meta.get('findings', 0), 'finding')}"
                 + "".join(f"; {n} more in the {e(w)} engine's report" for w, n in (meta.get("elsewhere") or {}).items())
                 + (f"; {e(meta['not_looked_at'])}" if meta.get("not_looked_at") else "") + "</p>"
                 f"<table><tr><th>finding</th><th>where</th><th>what</th><th>state</th><th>how often it runs</th><th>proof and hand-off</th></tr>"
                 f"{rows}</table>")
    return "".join(parts + later)
