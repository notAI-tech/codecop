"""Coverage: of everything in the repo, how much was found, understood and examined.

Every number here is counted from the stage files (inventory.json, rank.json,
bench.json) and from the status report gives each candidate, so `codecop report`
and `codecop coverage` can recompute it for a run of any age. No agent, no network.

The shape is documented in schemas/run_bundle.schema.json under `$defs.coverage`.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from . import engines
from .rank import SYSTEM_TABLE, eligible as rank_eligible, in_paths, site_role

SCHEMA_VERSION = 1
ENTRY_KINDS = ("http", "workflow", "activity", "job", "consumer", "cli", "main")
UNRESOLVED = ("unresolved", "parameter")
WRITES = ("insert", "update", "delete")
ONE_OFF_ROLES = ("script", "migration", "tooling")
STATUSES = ("verified", "unverified", "rejected", "failed")
FUNNEL = ("found", "non_test", "resolved", "parsed", "engine_known", "understood", "with_entry_point")
# Why a call site was not looked at, first match wins. `sites` over all reasons plus the examined sites is every site.
REASONS = ("test", "script_or_migration", "no_sql_text", "unresolved_sql", "engine_unknown", "other_engine", "write", "not_a_read",
           "no_table", "outside_paths", "unchanged", "budget_reached", "agent_failed", "not_request_path", "below_cutoff")
WRAPPER = "parameter"          # resolution of a call site whose SQL arrives as a parameter of a wrapper


def no_text(sites: list[dict]) -> dict:
    """Non-test call sites that hold no SQL text at all: a sink whose argument discover could not resolve, and wrappers
    that receive their SQL as a parameter. They can not be ranked or matched to a query log (both read the text), so
    they are counted here instead of being absent. {sites, unresolved, wrapper, by_engine}."""
    rows = [s for s in sites if not is_test(s) and not (s.get("sql") or "").strip()]
    return {"sites": len(rows), "wrapper": sum(1 for s in rows if s.get("resolution") == WRAPPER),
            "unresolved": sum(1 for s in rows if s.get("resolution") != WRAPPER),
            "by_engine": dict(Counter(engine_of(s) for s in rows).most_common())}


def is_test(site: dict) -> bool:
    return bool(site.get("is_test")) or site.get("role") == "test"


def engine_of(site: dict) -> str:
    return site.get("engine") or "unknown"


def entry_kind(site: dict) -> str:
    """The kind of the nearest entry point; `test` for test code, `none` when nothing was traced."""
    if is_test(site):
        return "test"
    origins = site.get("origins") or []
    return (origins[0].get("kind") or "none") if origins else "none"


def unresolved_name(name: str) -> bool:
    return name.startswith("?") or any(mark in name for mark in "«»…")


def _funnel(sites: list[dict]) -> dict:
    """Counts at each step. Every step after `non_test` counts non-test sites only; `understood` is all three of
    resolved, parsed and engine_known."""
    row = dict.fromkeys(FUNNEL, 0)
    for s in sites:
        row["found"] += 1
        if is_test(s):
            continue
        row["non_test"] += 1
        resolved = s.get("resolution") not in UNRESOLVED and bool(s.get("sql"))
        parsed = bool(s.get("parse_ok"))
        known = bool(s.get("engine"))
        row["resolved"] += resolved
        row["parsed"] += parsed
        row["engine_known"] += known
        row["understood"] += resolved and parsed and known
        row["with_entry_point"] += bool(s.get("origins"))
    return row


def _grouped(sites: list[dict], key) -> dict:
    groups: dict[str, list[dict]] = {}
    for s in sites:
        groups.setdefault(key(s), []).append(s)
    return {name: _funnel(rows) for name, rows in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))}


def _tables(inventory: dict, sites: list[dict]) -> dict:
    definitions = inventory.get("tables") or []
    defined = {t["name"].split(".")[-1] for t in definitions if not unresolved_name(t["name"])} | \
        {v["name"].split(".")[-1] for v in inventory.get("views") or []}
    referenced: set[str] = set()
    unresolved: set[str] = set()
    by_engine: dict[str, set[str]] = {}
    sites_unresolved = 0
    for s in sites:
        if is_test(s):
            continue
        hit = False
        for name in s.get("tables") or []:
            if unresolved_name(name):
                unresolved.add(name)
                hit = True
            elif not SYSTEM_TABLE.match(name):
                short = name.split(".")[-1]
                referenced.add(short)
                by_engine.setdefault(engine_of(s), set()).add(short)
        sites_unresolved += hit
    return {
        "defined": len(defined),
        "defined_with_unresolved_name": len(definitions) - sum(1 for t in definitions if not unresolved_name(t["name"])),
        "referenced": len(referenced),
        "referenced_defined": len(referenced & defined),
        "referenced_undefined": len(referenced - defined),
        "defined_unreferenced": len(defined - referenced),
        "unresolved_names": len(unresolved),
        "sites_with_unresolved_name": sites_unresolved,
        "by_engine": {e: {"referenced": len(names), "referenced_undefined": len(names - defined)}
                      for e, names in sorted(by_engine.items(), key=lambda kv: (-len(kv[1]), kv[0]))},
    }


def _is_eligible(site: dict, engine: str, paths: list[str]) -> bool:
    try:
        return rank_eligible(site, engine, paths)
    except KeyError:        # an inventory from before a field existed
        return False


def _reason(site: dict, engine: str, paths: list[str]) -> str:
    if is_test(site):
        return "test"
    if site_role(site) in ONE_OFF_ROLES:
        return "script_or_migration"
    if not (site.get("sql") or "").strip():
        return "no_sql_text"
    if site.get("resolution") in UNRESOLVED:
        return "unresolved_sql"
    if not site.get("engine"):
        return "engine_unknown"
    if site["engine"] != engine:
        return "other_engine"
    # labelled with the ranked engine, but the engine itself says it is not its SQL, or not a read it benchmarks
    skipped = engines.get(engine).skip_reason(site.get("sql") or "") or engines.get(engine).site_skip_reason(site)
    if skipped == "other_engine":
        return skipped
    if site.get("statement") in WRITES:
        return "write"
    if site.get("statement") != "select":
        return "not_a_read"
    tables = site.get("tables") or []
    if not tables or all(SYSTEM_TABLE.match(t) for t in tables):
        return "no_table"
    if skipped:
        return skipped
    if not in_paths(site, paths):
        return "outside_paths"
    return "below_cutoff"


def _benchmarked(bench: dict | None) -> tuple[set[str], Counter]:
    """Finding labels whose baseline ran at the largest scale, and the variant verdicts there."""
    scales = (bench or {}).get("scales") or []
    if not scales:
        return set(), Counter()
    largest = scales[-1].get("findings") or []
    ran = {f["finding"] for f in largest if (f.get("baseline") or {}).get("ok")}
    verdicts = Counter(v.get("verdict") or "untested" for f in largest if f["finding"] in ran for v in f.get("variants") or [])
    return ran, verdicts


def _not_benchmarked(bench: dict | None) -> set[str]:
    """Finding labels that were not measured at the largest scale because one of their tables was not built."""
    scales = (bench or {}).get("scales") or []
    return {f["finding"] for f in (scales[-1].get("findings") or []) if f.get("not_benchmarked")} if scales else set()


def _measured_load(matchdata: dict, stage_sets: dict[str, set[str]]) -> dict:
    """What share of the database's measured read load each step of the funnel stands for.

    The load is bytes read by SELECTs in the workload window, from the real query log. A real statement counts
    for a step when a call site it was matched to (exactly or through a template) reached that step. `likely`
    matches are reported on their own and never counted as examined."""
    queries = matchdata.get("queries") or []
    w = matchdata.get("workload") or {}
    total_bytes, total_exec = int(w.get("read_bytes") or 0), int(w.get("executions") or 0)

    def part(rows: list[dict]) -> dict:
        b, n = sum(q["read_bytes"] for q in rows), sum(q["executions"] for q in rows)
        return {"shapes": len(rows), "read_bytes": b, "executions": n,
                "share_of_read_bytes": round(b / total_bytes, 4) if total_bytes else 0.0,
                "share_of_executions": round(n / total_exec, 4) if total_exec else 0.0}

    sure = [q for q in queries if q["match"] in ("exact", "template", "tag")]
    out = {
        "engine": matchdata.get("engine", ""), "window_hours": matchdata.get("window_hours"), "since": matchdata.get("since", ""),
        "read_bytes": total_bytes, "executions": total_exec, "shapes": int(w.get("shapes_total") or 0),
        "kept": part(queries),                               # the heaviest shapes the pull kept; the rest was not looked at
        "matched": part(sure),
        "likely": part([q for q in queries if q["match"] in ("likely", "part")]),      # located or guessed, not proven
        "unmatched": part([q for q in queries if q["match"] == "none"]),
    }
    for step in ("examined", "candidate", "benchmarked", "verified"):
        ids = stage_sets.get(step) or set()
        out[step] = part([q for q in sure if ids.intersection(q["site_ids"])])
    return out


def compute(inventory: dict, rank: dict | None = None, bench: dict | None = None,
            statuses: dict[str, str] | None = None, matchdata: dict | None = None) -> dict:
    """The coverage object. `statuses` maps a candidate's call-site id to its finding status (report's verdict).
    `matchdata`: the real workload matched to call sites (db_match.json for the ranked engine), when there is one."""
    sites = inventory.get("call_sites") or []
    summary = inventory.get("summary") or {}
    out = {
        "schema_version": SCHEMA_VERSION,
        "engine": (rank or {}).get("engine", ""),
        "stages": {"discover": True, "rank": rank is not None, "bench": bench is not None},
        "files": {"scanned": int(summary.get("files_scanned") or 0), "with_sql": len({s["file"] for s in sites})},
        "sites": {**_funnel(sites), "by_engine": _grouped(sites, engine_of), "by_entry_kind": _grouped(sites, entry_kind)},
        "tables": _tables(inventory, sites),
        "no_text": no_text(sites),
    }

    by_id = {s["id"]: s for s in sites if s.get("id")}
    engine = out["engine"]
    paths = list((rank or {}).get("paths") or [])
    eligible = [s for s in sites if _is_eligible(s, engine, paths)] if rank else []

    def covered(ids) -> set[str]:
        """The call sites the given ids stand for: the site itself and every eligible site with the same SQL
        (the shortlist keeps one site per distinct SQL)."""
        hashes = {by_id[i].get("sql_hash") for i in ids if i in by_id} - {"", None}
        return {i for i in ids if i in by_id} | {s["id"] for s in eligible if s.get("sql_hash") in hashes}

    statuses = statuses or {}
    stage_sets: dict[str, set[str]] = {}
    if rank:
        depth = rank.get("depth") or "top"
        batches = rank.get("batches")           # None for a rank.json from before batches: one call, all of it examined
        done = {b["index"] for b in batches if b.get("status") == "done"} if batches is not None else None
        why = {b["index"]: ("budget_reached" if b.get("reason") == "budget" else "agent_failed") for b in batches or []
               if b.get("status") != "done"}
        planned = rank.get("shortlist") or []
        planned_ids = [s["id"] for s in planned]
        examined_ids = [s["id"] for s in planned if done is None or s.get("batch") in done]
        missed = {reason: covered([s["id"] for s in planned if why.get(s.get("batch")) == reason]) for reason in set(why.values())}
        candidates = [c for c in rank.get("candidates") or [] if c["id"] in set(examined_ids)]
        candidate_ids = [c["id"] for c in candidates]
        ran, verdicts = _benchmarked(bench)
        benchmarked_ids = [c["id"] for c in candidates if c["finding"] in ran]
        verified_ids = [i for i in candidate_ids if statuses.get(i) == "verified"]
        stage_sets = {"examined": covered(examined_ids), "candidate": covered(candidate_ids),
                      "benchmarked": covered(benchmarked_ids), "verified": covered(verified_ids)}
        rejected = {r["id"]: r for r in rank.get("rejected") or [] if r.get("id") in set(examined_ids) - set(candidate_ids)}
        status_counts = Counter(statuses.get(i, "unverified") for i in candidate_ids)
        steps = ("select_sites", "examined_sites", "candidates", "benchmarked", "verified")
        by_kind: dict[str, dict] = {}
        for name, ids in zip(steps, ([s["id"] for s in eligible], stage_sets["examined"], candidate_ids, benchmarked_ids, verified_ids)):
            for i in ids:
                if i in by_id:
                    by_kind.setdefault(entry_kind(by_id[i]), dict.fromkeys(steps, 0))[name] += 1
        out["ranked"] = {
            "engine": engine,
            "depth": depth,
            "select_sites": len(eligible),
            "select_sites_at_rank": int(rank.get("select_sites") or 0),
            "distinct_sql": len({s.get("sql_hash") for s in eligible}),
            "planned": len(planned_ids),
            "batches": {"total": len(batches or []) or (1 if planned_ids else 0),
                        "done": len(done) if done is not None else (1 if planned_ids else 0),
                        "failed": sum(1 for b in batches or [] if b.get("status") == "failed"),
                        "skipped": sum(1 for b in batches or [] if b.get("status") == "skipped")},
            "examined": len(examined_ids),
            "examined_sites": len(stage_sets["examined"]),
            "candidates": len(candidate_ids),
            "rejected_by_agent": len(rejected),
            "rejected_reasons": dict(Counter(r.get("code") or "other" for r in rejected.values()).most_common()),
            "no_outcome": len(set(examined_ids) - set(candidate_ids) - set(rejected)),
            "benchmarked": len(benchmarked_ids),
            # candidates nothing was measured for because a table they read could not be built (they are `failed`)
            "not_benchmarked": len([c for c in candidates if c["finding"] in _not_benchmarked(bench)]),
            **{s: status_counts.get(s, 0) for s in STATUSES},
            "variants": {"proposed": sum(len(c.get("variants") or []) for c in candidates),
                         "measured": sum(verdicts.values()), "by_verdict": dict(verdicts.most_common())},
            "by_entry_kind": dict(sorted(by_kind.items(), key=lambda kv: (-kv[1]["select_sites"], kv[0]))),
        }
        examined = stage_sets["examined"]
        scope = rank.get("scope") if isinstance(rank.get("scope"), dict) else None
        in_scope = set(scope.get("site_ids") or []) if scope else None
        if scope:
            out["ranked"]["scope"] = {k: scope.get(k) for k in ("mode", "ref", "base", "files_changed", "functions_changed", "sites")}
        reasons: dict[str, Counter] = {}
        for s in sites:
            sid = s.get("id")
            if sid in examined:
                continue
            reason = next((r for r, ids in missed.items() if sid in ids), None) or _reason(s, engine, paths)
            if reason == "below_cutoff" and in_scope is not None and sid not in in_scope:
                reason = "unchanged"            # a --changed-since scan: eligible, but the change does not touch it
            if reason == "below_cutoff" and depth == "paths":
                reason = "not_request_path"
            reasons.setdefault(reason, Counter())[engine_of(s)] += 1
        out["examined_sites"] = len(examined)
        out["not_examined"] = [{"reason": r, "sites": sum(reasons[r].values()), "by_engine": dict(reasons[r].most_common())}
                               for r in REASONS if r in reasons]
    else:
        out["ranked"] = None
        out["examined_sites"] = 0
        out["not_examined"] = []

    out["entry_points"] = _entry_points(inventory, sites, stage_sets)
    out["measured_load"] = _measured_load(matchdata, stage_sets) if matchdata else None
    return out


def _entry_points(inventory: dict, sites: list[dict], stage_sets: dict[str, set[str]]) -> dict:
    """Entry points by kind, and how far down the funnel the SQL they reach got.

    Which entry point reaches which site is read from `call_sites[].origins`, and discover keeps only the
    nearest few origins per site. `reaching_sql` is exact (discover counts it per entry point); the later
    steps are lower bounds whenever `sites_with_more_origins` is not zero."""
    steps = ("reaching_examined", "reaching_candidate", "reaching_benchmarked", "reaching_verified")
    listed = [e for e in inventory.get("entry_points") or [] if e.get("kind") != "test"]
    known = {(e["kind"], e["name"], e["file"], e.get("line")) for e in listed}
    reached: dict[str, set[tuple]] = {step: set() for step in steps}
    reaching_sql: set[tuple] = set()
    cut = 0
    for s in sites:
        if is_test(s):
            continue
        keys = [(o.get("kind"), o.get("name"), o.get("file"), o.get("line")) for o in s.get("origins") or []]
        reaching_sql.update(keys)
        if s.get("id") in stage_sets.get("examined", ()):
            cut += (s.get("origin_count") or 0) > len(keys)
        for step in steps:
            if s.get("id") in stage_sets.get(step.removeprefix("reaching_"), ()):
                reached[step].update(keys)

    def row(entries: list[dict]) -> dict:
        keys = {(e["kind"], e["name"], e["file"], e.get("line")) for e in entries}
        return {
            "total": len(entries),
            "reaching_sql": sum(1 for e in entries if (e.get("sites") or 0) > 0 or
                                (e["kind"], e["name"], e["file"], e.get("line")) in reaching_sql),
            **{step: len(keys & reached[step]) for step in steps},
        }

    kinds = list(ENTRY_KINDS) + sorted({e["kind"] for e in listed} - set(ENTRY_KINDS))
    return {
        **row(listed),
        "by_kind": {k: row([e for e in listed if e["kind"] == k]) for k in kinds},
        "test_entry_points": sum(1 for e in inventory.get("entry_points") or [] if e.get("kind") == "test"),
        "sites_with_more_origins": cut,
        "unlisted_origins": len(reaching_sql - known),
    }


def from_stages(inventory: dict, rank: dict | None, profile: dict | None, bench: dict | None, facts=None) -> dict:
    """Coverage from whatever stage files a run left behind. `facts`: the pulled real-database files, if any."""
    if rank is None:
        engines_seen = (facts.matchdata.get("engines") or {}) if facts else {}
        return compute(inventory, matchdata=next(iter(engines_seen.values()), None))
    from .report import build_findings      # report imports this module

    return build_findings(rank, profile, bench, inventory, facts)["coverage"]


def table_rows(cov: dict) -> dict[str, list[list[str]]]:
    """The funnel as rows of text, for `codecop coverage`. One list of rows per table, the first row is the header."""
    def n(value) -> str:
        return f"{value:,}" if isinstance(value, int) else str(value)

    sites = cov["sites"]
    funnel = [["", "found", "not test", "resolved", "parses", "engine known", "all three", "entry point"]]
    for label, row in [("all", sites)] + [(f"engine {k}", v) for k, v in sites["by_engine"].items()] \
            + [(f"from {k}", v) for k, v in sites["by_entry_kind"].items()]:
        funnel.append([label] + [n(row[k]) for k in FUNNEL])
    ep = cov["entry_points"]
    entries = [["entry points", "total", "reach SQL", "examined", "candidate", "benchmarked", "verified"]]
    for label, row in [("all", ep)] + list(ep["by_kind"].items()):
        entries.append([label] + [n(row[k]) for k in ("total", "reaching_sql", "reaching_examined", "reaching_candidate",
                                                       "reaching_benchmarked", "reaching_verified")])
    t = cov["tables"]
    tables = [["tables", "defined", "referenced", "referenced, no definition", "unresolved names"],
              ["all", n(t["defined"]), n(t["referenced"]), n(t["referenced_undefined"]), n(t["unresolved_names"])]]
    tables += [[f"engine {k}", "", n(v["referenced"]), n(v["referenced_undefined"]), ""] for k, v in t["by_engine"].items()]
    out = {"sites": funnel, "entry_points": entries, "tables": tables}
    nt = cov.get("no_text") or {}
    if nt.get("sites"):
        out["no_text"] = [["no SQL text (never ranked or matched)", "sites", "unresolved", "wrapper", "by engine"],
                          ["all", n(nt["sites"]), n(nt["unresolved"]), n(nt["wrapper"]),
                           ", ".join(f"{k} {v:,}" for k, v in (nt.get("by_engine") or {}).items())]]
    r = cov.get("ranked")
    if r:
        b = r["batches"]
        out["ranked"] = [
            [f"{r['engine']} ({r['depth']})", "SELECT sites", "examined", "candidates", "rejected by agent", "benchmarked",
             "verified", "unverified", "rejected", "failed"],
            ["all", n(r["select_sites"]), f"{n(r['examined'])} queries ({n(r['examined_sites'])} sites, {b['done']}/{b['total']} batches)",
             n(r["candidates"]), n(r["rejected_by_agent"]), n(r["benchmarked"]), n(r["verified"]), n(r["unverified"]),
             n(r["rejected"]), n(r["failed"])],
        ] + [[f"from {k}", n(v["select_sites"]), n(v["examined_sites"]), n(v["candidates"]), "", n(v["benchmarked"]),
              n(v["verified"]), "", "", ""] for k, v in r["by_entry_kind"].items()]
        out["not_examined"] = [["not examined", "sites", "by engine"]] + [
            [x["reason"], n(x["sites"]), ", ".join(f"{k} {v:,}" for k, v in x["by_engine"].items())] for x in cov["not_examined"]]
    m = cov.get("measured_load")
    if m:
        def gb(part: dict) -> list[str]:
            return [f"{part['read_bytes'] / 1e9:,.1f} GB", f"{part['share_of_read_bytes']:.1%}", n(part["executions"]), f"{part['share_of_executions']:.1%}"]
        window = f"last {m['window_hours']} h" if m.get("window_hours") else "since statistics reset"
        out["measured_load"] = [[f"measured load ({window})", "bytes read", "share", "executions", "share"],
                                ["all SELECTs", f"{m['read_bytes'] / 1e9:,.1f} GB", "100%", n(m["executions"]), "100%"]] + [
            [label, *gb(m[key])] for label, key in (("heaviest shapes kept", "kept"), ("matched to a call site", "matched"),
                                                    ("likely match (not counted)", "likely"), ("no call site in this repo", "unmatched"),
                                                    ("examined", "examined"), ("candidates", "candidate"),
                                                    ("benchmarked", "benchmarked"), ("verified", "verified"))]
    return out


# =====================================================================================================================
# Repository coverage: the judged share of the query and write sites. This is THE coverage number: `codecop coverage`,
# the report, the upload, the console and `codecop ci comment` all read it from here.
#
# D = every non-test call site that sends a query or a write (SELECT, INSERT, UPDATE, DELETE) in any engine, plus sites
# with no SQL text, plus the sites the per-library probes find and discovery does not (discover/probes.py). Migration
# DDL, session statements (SET, BEGIN, ...) and other statements are counted apart, on their own line (`left_out`).
#
# A site is judged when its statement has an outcome in the run of its engine: fixed (improved), blocked (needs another
# fix) or nothing_to_gain; or when it is a member of a loop pattern that was fixed or needs another fix. Every site that
# shares a site's SQL (sql_hash) shares its outcome. Judged by measurement = fixed, blocked, or nothing to gain decided
# by the sandbox or the measured load (`from` sandbox|measured); the rest (the agent's word, catalog row counts) is
# judged "on the agent's word or catalog" and counted apart.
#
# Funnel (a site counts at a stage when it passed every stage before; a judged site passed them all):
#   sites -> statement obtained -> plans (parses, and plans when a plan gate ran) -> runs with rows -> outcome
# Every site that is not judged carries exactly one reason and one next step (coverage_reasons.py).
#
# A multi-engine out directory (`--engine auto`: engines.json + one directory per engine, one shared inventory) gives
# one number for the whole repository: a site is judged when the run of its own engine judged it.
# =====================================================================================================================

REPO_SCHEMA_VERSION = 1
D_STATEMENTS = ("select", "insert", "update", "delete")
JUDGED_STATES = ("fixed", "blocked", "nothing_to_gain")
MEASURED_FROM = ("sandbox", "measured")
STAGES = ("sites", "obtained", "plans", "runs", "outcome")
STAGE_LABELS = {"sites": "call sites", "obtained": "statement obtained", "plans": "plans", "runs": "runs, returns rows", "outcome": "outcome"}
LEGACY_REASONS = {"sql_assembled_at_run_time": "assembled_needs_pull"}
SETTINGS = {
    # `codecop coverage --check` fails under this judged share (percent of the sites; 0 = no floor)
    "min_judged_share": 0.0,
    # ... or when the judged share dropped by more than this many points against the previous scan of the branch
    "max_drop": 5.0,
    # how many scans `coverage_history.json` keeps
    "history": 200,
    # entry points and file names `checked` lists (coverage_checked.py); the counts are always whole
    "list_rows": 5000,
}


def coverage_settings(config: dict | None) -> dict:
    """The `[coverage]` table of codecop.toml over the defaults. A share given as a fraction (0.65) is read as 65%."""
    out = dict(SETTINGS)
    for k, v in (config or {}).items():
        if k in SETTINGS and isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = float(v) if k not in ("history", "list_rows") else int(v)
    if 0 < out["min_judged_share"] <= 1:
        out["min_judged_share"] *= 100
    return out


def _load(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


class EngineRun:
    """The stage files of one engine's run that coverage reads. Any of them may be missing (a run that stopped)."""

    def __init__(self, engine: str, findings: dict | None = None, rank: dict | None = None, bench: dict | None = None,
                 loops: dict | None = None, match: dict | None = None, directory: str = ""):
        self.engine = engine
        self.findings = findings or {}
        self.rank = rank or {}
        self.bench = bench or {}
        self.loops = loops or {}
        self.match = match or {}
        self.directory = directory

    @classmethod
    def from_dir(cls, d: Path, engine: str = "") -> "EngineRun | None":
        findings = _load(d / "findings.json") or {}
        rank = _load(d / "rank.json") or {}
        engine = engine or findings.get("engine") or rank.get("engine") or ""
        if not engine:
            return None
        match_doc = _load(d / "db_match.json") or (_load(d.parent / "db_match.json") if d.parent != d else None) or {}
        run = cls(engine, findings, rank, _load(d / "bench.json"), _load(d / "loops.json"),
                  (match_doc.get("engines") or {}).get(engine), d.name)
        run.baseline = _load(d / "baseline.json") or {}
        return run

    def outcomes(self, hash_of: dict[str, str]) -> tuple[dict[str, dict], set[str], set[str]]:
        """(outcome by sql_hash, hashes asked about, hashes whose baseline ran and read rows)."""
        f = self.findings
        oc: dict[str, dict] = {}
        rank = {"fixed": 4, "blocked": 3, "nothing_to_gain": 2}
        for x in f.get("findings") or []:
            o = dict(x.get("outcome") or {})
            o["_finding"] = x.get("finding") or x.get("label") or ""
            if rank.get(str((oc.get(x["id"]) or {}).get("state")), 0) > rank.get(str(o.get("state")), 0):
                continue        # a site measured in several shapes (writes shape_sites) keeps its most telling outcome
            oc[x["id"]] = o
        # what the free baseline pass measured (bench.json outcomes by finding label, baseline.json: label -> call sites),
        # also for statements the report then filed under the agent's verdict
        bench_oc = (self.bench or {}).get("outcomes") or {}
        measured_of: dict[str, dict] = {}
        for st in (getattr(self, "baseline", None) or {}).get("statements") or []:
            o = bench_oc.get(st.get("finding") or "") if isinstance(bench_oc, dict) else None
            if isinstance(o, dict) and o.get("state") in JUDGED_STATES and o.get("from") in MEASURED_FROM:
                for sid in st.get("site_ids") or []:
                    measured_of.setdefault(sid, {**o, "_finding": st.get("finding")})
        for r in f.get("rejected_by_agent") or []:
            if r.get("id") and r["id"] not in oc:
                oc[r["id"]] = dict(measured_of.get(r["id"]) or r.get("outcome") or {})
        for sid, o in measured_of.items():
            cur = oc.get(sid)
            if cur is None or (cur.get("state") not in ("fixed", "blocked") and cur.get("from") not in MEASURED_FROM):
                oc[sid] = dict(o)       # a measurement beats an opinion about the same statement
        for u in (f.get("outcomes") or {}).get("unanswered") or []:
            if u.get("id"):
                oc.setdefault(u["id"], {"state": u.get("state"), "reason": u.get("reason")})
        from .reconstruction import signature
        representatives = {c["id"]: c for c in self.rank.get("candidates", []) if c.get("reconstruction")}
        executed = set()
        base_ok: dict[str, bool] = {}
        for sc in self.bench.get("scales") or []:
            for bf in sc.get("findings") or []:
                b = bf.get("baseline") or {}
                if b.get("ok") and bf.get("reconstruction"):
                    executed.add((bf.get("finding"), bf["reconstruction"]))
                base_ok[bf.get("finding")] = base_ok.get(bf.get("finding"), False) or (bool(b.get("ok")) and (b.get("read_rows") or 0) > 0)
        label_of = {x["id"]: x.get("finding") for x in f.get("findings") or [] if x.get("id")}
        by_hash: dict[str, dict] = {}
        ran: set[str] = set()
        for qid, o in oc.items():
            c = representatives.get(qid)
            if c and (c["finding"], signature(c)) not in executed:
                continue
            h = hash_of.get(qid)
            if not h:
                continue
            cur = by_hash.get(h)
            measured = lambda x: x.get("state") in ("fixed", "blocked") or x.get("from") in MEASURED_FROM  # noqa: E731
            if cur is None or (o.get("state") in JUDGED_STATES and cur.get("state") not in JUDGED_STATES) or \
                    (o.get("state") in JUDGED_STATES and measured(o) and not measured(cur)):
                by_hash[h] = o      # a measurement beats an opinion about the same statement
            if base_ok.get(label_of.get(qid)):
                ran.add(h)
        asked = {hash_of[x["id"]] for k in ("shortlist", "rejected", "candidates") for x in self.rank.get(k) or []
                 if isinstance(x, dict) and hash_of.get(x.get("id"))}
        asked |= set(by_hash)
        return by_hash, asked, ran

    def loop_states(self) -> dict[str, str]:
        """Only the member's own benchmark is evidence. A pattern can contain skipped siblings."""
        out: dict[str, str] = {}
        priority = {"ran": 1, "nothing_to_gain": 2, "blocked": 3, "fixed": 4}
        for pat in self.loops.get("patterns") or []:
            for mem in pat.get("members") or []:
                sid = mem.get("site_id")
                result = mem.get("result") or {}
                if not sid or result.get("skip") or result.get("site_id", sid) != sid:
                    continue
                baselines = (run.get("baseline") for run in (result.get("runs") or {}).values() if isinstance(run, dict))
                if not any(isinstance(b, dict) and b and b.get("ok") is not False for b in baselines):
                    continue
                verdict = (mem.get("outcome") or {}).get("state")
                # A verified batch can still be waiting for review or a real item count.
                st = verdict if verdict in JUDGED_STATES else "ran"
                if priority[st] > priority.get(out.get(sid, ""), 0):
                    out[sid] = st
        return out


def out_layout(out_dir: Path) -> tuple[Path, dict | None, list[EngineRun]]:
    """(directory holding the shared inventory, engines.json or None, one EngineRun per engine). Works on a single-engine
    out directory, on the top of a multi-engine one, and on one engine's directory inside it (it then reads the whole)."""
    out_dir = Path(out_dir)
    top = out_dir
    if not (top / "engines.json").exists() and (top.parent / "engines.json").exists():
        top = top.parent
    index = _load(top / "engines.json")
    runs: list[EngineRun] = []
    if isinstance(index, dict) and isinstance(index.get("engines"), list):
        dirs = [(top / (e.get("dir") or e.get("engine") or ""), e.get("engine") or "") for e in index["engines"]]
        # engines.json is written after each engine finishes: the engine whose report runs now is not in it yet
        listed = {d.resolve() for d, _ in dirs if d.is_dir()}
        dirs += [(d, "") for d in sorted(top.iterdir()) if d.is_dir() and d.resolve() not in listed and (d / "inventory.json").exists()
                 and ((d / "findings.json").exists() or (d / "rank.json").exists())]
        for d, eng in dirs:
            run = EngineRun.from_dir(d, eng) if d.is_dir() else None
            if run and run.engine not in {r.engine for r in runs}:
                runs.append(run)
        return top, index, runs
    run = EngineRun.from_dir(out_dir)
    return out_dir, None, [run] if run else []


def _is_d(site: dict, got: str) -> bool:
    if (site.get("pass_through") or site.get("other_store")) and got == "none":
        return False        # a wrapper's own sink call: its callers are the sites; or a search-engine request, not SQL
    return (site.get("statement") or "unknown") in D_STATEMENTS or got == "none"


def _left_out_kind(site: dict, mech: str) -> str:
    st = site.get("statement") or "unknown"
    if st == "ddl":
        return "migration_ddl" if mech == "sqlfile_migration_ddl" or site_role(site) == "migration" else "ddl"
    if st == "other":
        return "session_and_other"
    if site.get("pass_through"):
        return "wrapper_pass_through"
    if site.get("other_store"):
        return "other_store"
    return "unknown_kind"


def _reason_of(site: dict, got: str, run_engines: set[str], run: dict) -> str:
    """The first reason that applies, in funnel order."""
    if got == "none":
        return "no_statement_text"
    if got == "partial":
        from .sqlcut import cut_parts
        return "sql_cut_off" if cut_parts(site.get("sql") or "") else "run_time_parts"
    if not site.get("parse_ok"):
        return "does_not_parse"
    plan = site.get("plan")
    if isinstance(plan, dict) and plan.get("ok") is False:
        return plan.get("reason") or "does_not_plan"
    engine = site.get("engine") or ""
    if not engine:
        return "engine_unknown"
    if engine not in run_engines:
        return "other_engine"
    if run.get("state") == "not_judged" and run.get("reason"):
        return LEGACY_REASONS.get(run["reason"], run["reason"])
    if (site.get("statement") or "") in WRITES:
        return "write_never_benchmarked"
    if not run.get("asked"):
        return "select_never_asked"
    return "variants_not_asked" if run.get("ran") else "asked_no_outcome"


KINDS = ("read", "write", "kind_unknown")
# "unknown": the site's SQL or engine is not known (no statement, run-time parts, missed by discovery, engine unknown)
UNKNOWN_ALSO = ("engine_unknown",)


def kind_of(row: dict) -> str:
    """read (SELECT), write (INSERT/UPDATE/DELETE) or kind_unknown (no statement text, or found only by a probe): a site
    of unknown kind may be a read, so the read view counts it."""
    if row.get("access_method"):
        return row["access_method"]["operation"]
    st = row.get("statement") or "unknown"
    return "read" if st == "select" else "write" if st in WRITES else "kind_unknown"


def _is_unknown(reason: str) -> bool:
    from . import coverage_reasons as R
    return reason in UNKNOWN_ALSO or R.get(reason).stage == "obtained"


def kind_view(rows: list[dict], kinds: tuple[str, ...]) -> dict:
    """The judged, measured and unknown shares of the sites of the given kinds. The read view takes `read` and
    `kind_unknown` (a site whose statement is not known may be a read; it is counted, never dropped)."""
    sel = [r for r in rows if r.get("kind", kind_of(r)) in kinds]
    n = len(sel)

    def pct(k: int) -> float:
        return round(100 * k / n, 1) if n else 0.0

    judged = [r for r in sel if r["state"] != "not_judged"]
    measured = sum(1 for r in judged if r["measured"])
    unknown = Counter(r["reason"] for r in sel if r["state"] == "not_judged" and _is_unknown(r["reason"]))
    other = Counter(r["reason"] for r in sel if r["state"] == "not_judged" and not _is_unknown(r["reason"]))
    by_engine: dict[str, dict] = {}
    for r in sel:
        e = by_engine.setdefault(r["engine"], {"sites": 0, "judged": 0, "judged_measured": 0, "unknown": 0})
        e["sites"] += 1
        e["judged"] += r["state"] != "not_judged"
        e["judged_measured"] += r["measured"]
        e["unknown"] += r["state"] == "not_judged" and _is_unknown(r["reason"])
    return {"kinds": list(kinds), "sites": n, "kind_unknown": sum(1 for r in sel if r.get("kind", kind_of(r)) == "kind_unknown"),
            "judged": len(judged), "judged_share": pct(len(judged)),
            "judged_measured": measured, "judged_measured_share": pct(measured),
            "unknown": sum(unknown.values()), "unknown_share": pct(sum(unknown.values())),
            "known_not_judged": sum(other.values()), "known_not_judged_share": pct(sum(other.values())),
            "outcomes": {"improved": sum(r["state"] == "fixed" for r in judged), "needs_another_fix": sum(r["state"] == "blocked" for r in judged),
                         "nothing_to_gain_measured": sum(r["state"] == "nothing_to_gain" and r["measured"] for r in judged),
                         "nothing_to_gain_word": sum(r["state"] == "nothing_to_gain" and not r["measured"] for r in judged)},
            "unknown_by_reason": dict(unknown.most_common()), "not_judged_by_reason": dict(other.most_common()),
            "by_engine": dict(sorted(by_engine.items(), key=lambda kv: -kv[1]["sites"]))}


def repository(inventory: dict, runs: list[EngineRun], probes: dict | None = None, *, with_sites: bool = False,
               families: dict | None = None) -> dict:
    """The repository coverage object (schemas/run_bundle.schema.json `$defs.repository_coverage`).

    `runs`: one EngineRun per engine that was scanned (a single-engine scan: one). `probes`: discover/probes.missed()
    for this inventory (inventory["probes"] when discover stored it); None counts no missed sites and says so."""
    from . import coverage_reasons as R, mechanism

    all_sites = inventory.get("call_sites") or []
    sites = [s for s in all_sites if not is_test(s)]
    hash_of = {s["id"]: s.get("sql_hash") for s in all_sites if s.get("id")}
    run_engines = {r.engine for r in runs}
    per_engine = {}
    representatives = {}
    for r in runs:
        # An empty or shared template hash cannot identify the particular branch the agent traced.
        keys = {c["id"]: "representative:" + c["id"] for c in r.rank.get("candidates", []) if c.get("reconstruction")}
        representatives.update({(r.engine, sid): key for sid, key in keys.items()})
        by_hash, asked, ran = r.outcomes({**hash_of, **keys})
        per_engine[r.engine] = (by_hash, asked, ran, r.loop_states())
    if probes is None:
        probes = inventory.get("probes") if isinstance(inventory.get("probes"), dict) else None
    from .file_roles import tests
    excluded = tests(inventory)
    learned = defaultdict(list)
    for s in sites:
        if s.get("access_method"):
            learned[s["file"]].append((s["line"], s.get("end_line") or s["line"]))
    missed = [m for m in (probes or {}).get("missed") or [] if m.get("file") not in excluded
              and not any(a <= m.get("line", 0) <= b for a, b in learned.get(m.get("file"), ()))]

    rows: list[dict] = []
    left_out: Counter = Counter()
    for s in sites:
        mech, got = mechanism.of(s)
        fam_state = ""
        own_hash = s.get("sql_hash")
        if families and s.get("id") in families:      # statement families (families/coverage_hook.py): run-time-built sites
            from .families.coverage_hook import apply as _family
            s, got, fam_state, ran_family, fam_from = _family(s, got, families[s["id"]])
        if not _is_d(s, got):
            left_out[_left_out_kind(s, mech)] += 1
            continue
        eng = s.get("engine") or ""
        if not eng and len(run_engines) == 1 and (next(iter(run_engines)), s.get("id")) in representatives:
            eng = next(iter(run_engines))
        representative = representatives.get((eng, s.get("id")))
        h = s.get("sql_hash")
        state, frm, basis, reason_o, asked, ran_ = "", "", "", "", False, False
        loop_ran = False
        if eng in per_engine:
            by_hash, asked_h, ran_h, loops = per_engine[eng]
            # a run-time-built site is measured through its family's variant, whose finding carries the site's own id
            # (so its outcome is filed under the site's own hash): either hash finds it
            hs = [representative] if representative else [x for x in (h, own_hash) if x]
            o = next((by_hash[x] for x in hs if (by_hash.get(x) or {}).get("state") in JUDGED_STATES), None) \
                or next((by_hash[x] for x in hs if x in by_hash), {})
            state, frm, reason_o = o.get("state") or "", o.get("from") or "", o.get("reason") or ""
            basis = (o.get("evidence") or {}).get("basis") or ""
            asked, ran_ = any(x in asked_h for x in hs), any(x in ran_h for x in hs)
            loop_ran = s.get("id") in loops
            if loops.get(s.get("id")) in JUDGED_STATES and (state not in JUDGED_STATES or
                                                           (loops[s["id"]] == "fixed" and state != "fixed")):
                # a loop fixed by batching is the site's fix even when one run of its statement is at the floor
                state, frm, reason_o = loops[s["id"]], "sandbox", "loop"
        # Variants can share SQL across drivers. A sibling engine's sandbox outcome
        # cannot establish a measurement for a driver the scan never started.
        if fam_state and state not in JUDGED_STATES and (eng in per_engine or fam_from == "catalog"):
            state, frm, ran_ = fam_state, fam_from, ran_ or ran_family
            basis = "catalog" if fam_from == "catalog" else basis
        if state not in JUDGED_STATES and site_role(s) == "migration" and not is_test(s):
            # a migration, seed or backfill runs once per deployment: nothing to gain, by rule (never asked, never indexed)
            state, frm, basis, reason_o = "nothing_to_gain", "rule", "runs_once", "runs_once"
        judged = state in JUDGED_STATES
        measured = judged and (state in ("fixed", "blocked") or frm in MEASURED_FROM)
        row = {"id": s.get("id"), "file": s.get("file"), "line": s.get("line"), "engine": eng or "unknown",
               "statement": s.get("statement") or "unknown", "mechanism": mech, "obtained": got,
               "state": state if judged else "not_judged", "measured": measured}
        row["role"] = site_role(s)
        if s.get("access_method"):
            row["access_method"] = {**s["access_method"], "method": s["sink"]}
        if (s.get("built") or {}).get("basis") == "python_stringified_values":
            row["representative"] = True
        if s.get("library_trace"):
            row["representative"] = True
            row["trace_statements"] = len(s["library_trace"]["statements"])
        if representative:
            row["representative"] = True
            if ran_ or measured:
                row.update(obtained="obtained", statement="select")
                got = "obtained"
        if judged:
            row["basis"] = "measured" if measured else ("catalog" if basis == "catalog" else "runs_once" if basis == "runs_once" else "agent")
            if reason_o == "loop":
                row["via_loop"] = True
        flags_obtained = judged or got == "obtained"
        plan = s.get("plan")
        flags_plans = judged or (flags_obtained and bool(s.get("parse_ok")) and not (isinstance(plan, dict) and plan.get("ok") is False))
        flags_runs = judged or loop_ran or (flags_plans and ran_)
        if isinstance(plan, dict) and plan.get("ok") and plan.get("repaired"):
            row["plan_repaired"] = True         # planned after the plan gate repaired its assembled schema or a stand-in
        row["stage"] = "outcome" if judged else "runs" if flags_runs else "plans" if flags_plans else "obtained" if flags_obtained else "sites"
        if not judged and ran_ and reason_o == "measured_not_reviewed":
            # A successfully executed template may still look partial in source.
            # Keep it out of the judged total until review reaches a decision.
            row.update(stage="runs", reason=reason_o)
        elif not judged and loop_ran:
            row["reason"] = "loop_awaiting_outcome"
        elif not judged:
            row["reason"] = _reason_of(s, got, run_engines, {"state": state, "reason": reason_o, "asked": asked, "ran": ran_})
        rows.append(row)
    roles_by_file: dict[str, set[str]] = {}
    for row in rows:
        roles_by_file.setdefault(row["file"], set()).add(row["role"])
    for m in missed:
        # Use the same scope as neighboring code. A command can legitimately
        # ship from scripts/. Mixed files keep uncertain calls in the app total.
        neighbors = roles_by_file.get(m.get("file"))
        role = site_role(m) if m.get("file") else "unknown"
        if neighbors and role != "migration":
            role = next(iter(neighbors)) if len(neighbors) == 1 else "unknown"
        rows.append({"id": None, "file": m.get("file"), "line": m.get("line"), "engine": "unknown", "statement": "unknown",
                     "mechanism": "missed", "obtained": "none", "state": "not_judged", "measured": False, "stage": "sites",
                     "reason": "missed_by_discovery", "library": m.get("library"),
                     "role": role})

    n = len(rows)
    order = {k: i for i, k in enumerate(STAGES)}

    def share(k: int, d: int = 0) -> float:
        d = d or n
        return round(100 * k / d, 1) if d else 0.0

    # Preserve the whole-repository funnel for history and checks. Show what
    # actually runs in the application separately, including unresolved probes.
    def scope(group: list[dict]) -> dict:
        total = len(group)
        judged_count = sum(r["state"] != "not_judged" for r in group)
        measured_count = sum(r["measured"] for r in group)
        return {"sites": total, "judged": judged_count, "judged_measured": measured_count,
                "judged_share": share(judged_count, total), "judged_measured_share": share(measured_count, total),
                "suspected": sum(r["mechanism"] == "missed" for r in group)}

    application = scope([r for r in rows if r["role"] not in ONE_OFF_ROLES])
    one_off = scope([r for r in rows if r["role"] in ONE_OFF_ROLES])
    once_n = sum(1 for r in rows if r.get("basis") == "runs_once")
    reached = {st: sum(1 for r in rows if order[r["stage"]] >= order[st]) for st in STAGES}
    judged_rows = [r for r in rows if r["state"] != "not_judged"]
    measured_n = sum(1 for r in judged_rows if r["measured"])
    outcomes = {"improved": sum(r["state"] == "fixed" for r in judged_rows), "needs_another_fix": sum(r["state"] == "blocked" for r in judged_rows),
                "nothing_to_gain_measured": sum(r["state"] == "nothing_to_gain" and r["measured"] for r in judged_rows),
                "nothing_to_gain_catalog": sum(r.get("basis") == "catalog" for r in judged_rows),
                "nothing_to_gain_agent": sum(r.get("basis") == "agent" for r in judged_rows),
                "nothing_to_gain_runs_once": sum(r.get("basis") == "runs_once" for r in judged_rows),
                "via_loop": sum(bool(r.get("via_loop")) for r in judged_rows)}
    # lost at each stage, grouped by reason: the stage a site did not reach
    lost: dict[str, Counter] = {}
    reasons: Counter = Counter()
    for r in rows:
        if r["state"] == "not_judged":
            nxt = STAGES[order[r["stage"]] + 1]
            lost.setdefault(nxt, Counter())[r["reason"]] += 1
            reasons[r["reason"]] += 1
    funnel = []
    for i, st in enumerate(STAGES):
        step = {"stage": st, "label": STAGE_LABELS[st], "sites": reached[st], "share": share(reached[st])}
        if st == "plans":
            step["repaired"] = sum(1 for r in rows if r.get("plan_repaired") and order[r["stage"]] >= order[st])
        if i:
            step["lost"] = [{"reason": k, "sites": v, "label": R.get(k).label, "next_step": R.get(k).next_step, "action": R.get(k).action}
                            for k, v in (lost.get(st) or Counter()).most_common()]
        funnel.append(step)
    by_mech: dict[str, dict] = {}
    for r in rows:
        m = by_mech.setdefault(r["mechanism"], {"mechanism": r["mechanism"], "label": mechanism.LABELS.get(r["mechanism"], r["mechanism"]),
                                                "sites": 0, "obtained": 0, "judged": 0, "judged_measured": 0})
        m["sites"] += 1
        m["obtained"] += order[r["stage"]] >= order["obtained"]
        m["judged"] += r["state"] != "not_judged"
        m["judged_measured"] += r["measured"]
    for m in by_mech.values():
        m["judged_share"] = share(m["judged"], m["sites"])
        m["obtained_share"] = share(m["obtained"], m["sites"])
    by_engine: dict[str, dict] = {}
    for r in rows:
        e = by_engine.setdefault(r["engine"], {"sites": 0, "judged": 0, "judged_measured": 0})
        e["sites"] += 1
        e["judged"] += r["state"] != "not_judged"
        e["judged_measured"] += r["measured"]
    repo = inventory.get("repo") or {}
    for r in rows:
        r["kind"] = kind_of(r)
    out = {
        "schema_version": REPO_SCHEMA_VERSION,
        "scope": "repository",
        "repo": {k: repo.get(k, "") for k in ("name", "commit", "branch")},
        "engines_scanned": sorted(run_engines),
        "sites": n,
        "judged": len(judged_rows), "judged_share": share(len(judged_rows)),
        "judged_measured": measured_n, "judged_measured_share": share(measured_n),
        "judged_on_word": len(judged_rows) - measured_n, "judged_on_word_share": share(len(judged_rows) - measured_n),
        "runs_once": once_n, "app_judged_share": application["judged_share"],
        "application": application, "one_off": one_off,
        "representative_measured": sum(bool(r.get("representative")) and r["measured"] for r in rows),
        "learned_calls": dict(Counter(r["access_method"]["library"] for r in rows if r.get("access_method"))),
        "outcomes": outcomes,
        "funnel": funnel,
        "not_judged": [{"reason": k, "sites": v, **{f: getattr(R.get(k), f) for f in ("stage", "label", "next_step", "action")}}
                       for k, v in reasons.most_common()],
        "by_mechanism": sorted(by_mech.values(), key=lambda m: -m["sites"]),
        "by_engine": dict(sorted(by_engine.items(), key=lambda kv: -kv[1]["sites"])),
        "left_out": {"sites": sum(left_out.values()), **dict(left_out.most_common())},
        "missed_by_discovery": {"counted": probes is not None, "sites": len(missed),
                                "by_library": dict(Counter(m["library"] for m in missed if m.get("library")))},
        "production": _production(runs, rows, hash_of, inventory),
        "reasons": R.vocabulary(),
        "reads": kind_view(rows, ("read", "kind_unknown")),
        "writes": kind_view(rows, ("write",)),
    }
    if with_sites:
        out["site_rows"] = rows
    return out


def _production(runs: list[EngineRun], rows: list[dict], hash_of: dict, inventory: dict) -> dict | None:
    """Weighted by the pulled workload of every engine that has one: the share of executions and of bytes read whose
    statement reached each stage. A shape counts at the furthest stage any call site it was located to reached; a
    shape no call site of this repository sends is `not_located`."""
    order = {k: i for i, k in enumerate(STAGES)}
    best_of_site = {r["id"]: r for r in rows if r.get("id")}
    keys = ("not_located",) + STAGES + ("judged_measured",)
    ex: Counter = Counter()
    rb: Counter = Counter()
    shapes = 0
    engines_with = []
    for run in runs:
        m = run.match or {}
        queries = m.get("queries") or []
        if not queries:
            continue
        engines_with.append({"engine": run.engine, "window_hours": m.get("window_hours"), "since": m.get("since", ""), "shapes": len(queries)})
        for q in queries:
            shapes += 1
            located = [best_of_site[i] for i in q.get("site_ids") or [] if i in best_of_site]
            e, b = int(q.get("executions") or 0), int(q.get("read_bytes") or 0)
            if not q.get("site_ids"):
                ex["not_located"] += e
                rb["not_located"] += b
                continue
            stage = max((order[r["stage"]] for r in located), default=0)
            for st in STAGES[:stage + 1]:
                ex[st] += e
                rb[st] += b
            if any(r["measured"] for r in located):
                ex["judged_measured"] += e
                rb["judged_measured"] += b
    if not engines_with:
        return None
    te = sum(v for k, v in ex.items() if k in ("not_located", "sites")) or 1
    tb = sum(v for k, v in rb.items() if k in ("not_located", "sites")) or 1
    return {"engines": engines_with, "shapes": shapes,
            "executions": {k: ex.get(k, 0) for k in keys}, "read_bytes": {k: rb.get(k, 0) for k in keys},
            "share_executions": {k: round(100 * ex.get(k, 0) / te, 1) for k in keys},
            "share_read_bytes": {k: round(100 * rb.get(k, 0) / tb, 1) for k in keys},
            "note": "the heaviest shapes the pull kept; `sites` = located to a call site of this repository"}


def probes_for(inventory: dict, repo_root: Path | None = None) -> dict | None:
    """The probe result discover stored, else the probes run now when the repository is on this machine."""
    if isinstance(inventory.get("probes"), dict):
        return inventory["probes"]
    root = repo_root or Path((inventory.get("repo") or {}).get("root") or "")
    if not str(root) or not root.is_dir():
        return None
    from .discover import probes
    return probes.missed(root, inventory.get("call_sites") or [])


def from_out_dir(out_dir: Path, repo_root: Path | None = None, *, with_sites: bool = False, settings: dict | None = None) -> dict | None:
    """Repository coverage from an out directory (single engine, `--engine auto`, or one engine's directory of it)."""
    top, index, runs = out_layout(Path(out_dir))
    inventory = _load(top / "inventory.json")
    if not isinstance(inventory, dict):
        return None
    from .families.coverage_hook import load as _families
    out = repository(inventory, runs, probes_for(inventory, repo_root), with_sites=True, families=_families(top))
    rows = out["site_rows"] if with_sites else out.pop("site_rows")
    try:
        from . import coverage_checked
        top_reason = out["not_judged"][0]["reason"] if out["not_judged"] else ""
        out["checked"] = coverage_checked.compute(inventory, rows, top, repo_root, settings,
                                                  {**{k: out[k] for k in ("sites", "judged", "judged_measured")}, "top_reason": top_reason})
    except Exception:  # noqa: BLE001 - the judged share is counted without it
        out["checked"] = None
    from . import scan_quality
    out["quality_checks"] = scan_quality.checks(inventory, rows, runs, scanned=(top / "scan.json").exists())
    from . import coverage_parts     # per engine and part, and what failed (coverage_parts.py)
    for key, fn in (("engine_parts", lambda: coverage_parts.engines(top, runs, rows, index)),
                    ("failures", lambda: coverage_parts.failures(top, index, runs, rows, ((out.get("checked") or {}).get("budget") or {}).get("command") or ""))):
        try:
            out[key] = fn()
        except Exception:  # noqa: BLE001 - the judged share is counted without it
            pass
    if index:
        out["engines_index"] = [{k: e.get(k) for k in ("engine", "dir", "status")} for e in index.get("engines") or []]
    try:
        from .kinds.ui import states as ui_states       # the frontend part: one state per interactive element
        fe = ui_states.load(top)
        if fe:
            out["frontend"] = {**{k: v for k, v in fe.items() if k != "rows"}, "part": ui_states.part(fe)}
    except Exception:  # noqa: BLE001 - the judged share is counted without it
        pass
    return out


def refresh_engines(top: Path) -> dict | None:
    """After the last engine of an `--engine auto` scan: the whole repository's coverage into <top>/coverage.json and into
    `coverage.repository` of every engine's findings.json, so each engine's run (and its upload) carries the same number.
    Never raises."""
    try:
        cov = from_out_dir(top)
        if cov is None:
            return None
        (Path(top) / "coverage.json").write_text(json.dumps(cov, indent=1, ensure_ascii=False))
        for run in out_layout(Path(top))[2]:
            path = Path(top) / run.directory / "findings.json"
            doc = _load(path)
            if isinstance(doc, dict) and isinstance(doc.get("coverage"), dict):
                prev = (doc["coverage"].get("repository") or {}).get("previous_judged_share")
                doc["coverage"]["repository"] = {**cov, "previous_judged_share": prev}
                path.write_text(json.dumps(doc, indent=1, ensure_ascii=False))
        return cov
    except Exception:  # noqa: BLE001
        return None


def judged_share(out_dir: Path, repo_root: Path | None = None) -> float | None:
    """The judged share of the query and write sites (percent, one decimal) for an out directory: the one number. None without an inventory."""
    cov = from_out_dir(out_dir, repo_root)
    return cov["judged_share"] if cov else None


# ---- history and the check ------------------------------------------------------------------------------------------

HISTORY_FILE = "coverage_history.json"


def history_entry(cov: dict) -> dict:
    return {"commit": cov["repo"].get("commit", ""), "branch": cov["repo"].get("branch", ""),
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "sites": cov["sites"],
            "judged_share": cov["judged_share"], "judged_measured_share": cov["judged_measured_share"],
            "obtained_share": next(f["share"] for f in cov["funnel"] if f["stage"] == "obtained"),
            "plans_share": next(f["share"] for f in cov["funnel"] if f["stage"] == "plans"),
            **({"reads_judged_share": cov["reads"]["judged_share"], "reads_judged_measured_share": cov["reads"]["judged_measured_share"],
                "reads_unknown_share": cov["reads"]["unknown_share"]} if cov.get("reads") else {})}


def previous_of(history: list[dict], cov: dict) -> dict | None:
    """The newest earlier scan of the same branch at another commit (the same commit scanned again replaces it)."""
    commit, branch = cov["repo"].get("commit", ""), cov["repo"].get("branch", "")
    for h in reversed(history or []):
        if h.get("branch") == branch and h.get("commit") != commit:
            return h
    return None


def remember(out_dir: Path, cov: dict, keep: int = SETTINGS["history"]) -> dict | None:
    """Adds this scan to <out>/coverage_history.json (replacing an entry of the same commit and branch) and returns the
    previous scan of the branch, if any. Never raises."""
    top, _, _ = out_layout(Path(out_dir))
    path = top / HISTORY_FILE
    doc = _load(path) or {}
    hist = [h for h in doc.get("scans") or [] if isinstance(h, dict)]
    prev = previous_of(hist, cov)
    entry = history_entry(cov)
    hist = [h for h in hist if not (h.get("commit") == entry["commit"] and h.get("branch") == entry["branch"])] + [entry]
    try:
        path.write_text(json.dumps({"schema_version": 1, "scans": hist[-max(1, keep):]}, indent=1))
    except OSError:
        pass
    return prev


def check(cov: dict, settings: dict, previous: dict | None) -> tuple[bool, list[str]]:
    """`codecop coverage --check`: (passed, one line per rule). Fails under the floor, or on a drop of more than max_drop
    points against the previous scan of the branch."""
    ok, lines = True, []
    share, floor = cov["judged_share"], settings["min_judged_share"]
    if floor > 0:
        if share < floor:
            ok = False
            lines.append(f"coverage check failed: {share:.1f}% < floor {floor:.1f}% (codecop.toml [coverage] min_judged_share)")
        else:
            lines.append(f"coverage check passed: {share:.1f}% >= floor {floor:.1f}% (codecop.toml [coverage] min_judged_share)")
    if previous is not None and previous.get("judged_share") is not None:
        drop = round(float(previous["judged_share"]) - share, 1)
        if drop > settings["max_drop"]:
            ok = False
            lines.append(f"coverage check failed: dropped {drop:.1f} points from {previous['judged_share']:.1f}% "
                         f"(previous scan {str(previous.get('commit', ''))[:7]}; [coverage] max_drop {settings['max_drop']:.1f})")
        else:
            lines.append(f"coverage check passed: {share:.1f}% against {previous['judged_share']:.1f}% before "
                         f"(drop allowed {settings['max_drop']:.1f} points)")
    if not lines:
        lines.append(f"coverage check passed: {share:.1f}% (no floor set and no previous scan of this branch)")
    return ok, lines


def one_line(cov: dict, previous: dict | None = None) -> str:
    """For the PR comment and logs: "coverage 20.0% of 1,000 query and write sites (3.0% measured), -0.4"."""
    s = f"coverage {cov['judged_share']:.1f}% of {cov['sites']:,} query and write sites ({cov['judged_measured_share']:.1f}% measured)"
    if (app := cov.get("application")) and (app["sites"] != cov["sites"] or app["suspected"]):
        s += f" · app {app['judged_measured']:,}/{app['sites']:,} measured"
        if app["suspected"]:
            noun = "site" if app["suspected"] == 1 else "sites"
            s += f" (includes {app['suspected']:,} suspected {noun})"
    elif cov.get("runs_once"):
        s += f", {cov['app_judged_share']:.1f}% without migrations and seeds"
    pending = sum(r["sites"] for step in cov.get("funnel") or [] if step["stage"] == "outcome"
                  for r in step.get("lost") or [] if r["reason"] == "measured_not_reviewed")
    if pending:
        s += f" · {pending} more benchmarked, awaiting review"
    if cov.get("representative_measured"):
        s += f" · {cov['representative_measured']} measured with representative SQL"
    if cov.get("learned_calls"):
        s += f" · {sum(cov['learned_calls'].values())} database calls identified by agent"
    if previous and previous.get("judged_share") is not None:
        s += f", {cov['judged_share'] - float(previous['judged_share']):+.1f}"
    if cov.get("frontend"):
        from .kinds.ui.states import clause
        s = clause(cov["frontend"]) if not cov.get("sites") else f"{s} · {clause(cov['frontend'])}"
    return s


def scan_line(cov: dict) -> str:
    """The end of every scan in the terminal: one_line, plus the census (an independent read) and what the ledger carried
    from earlier scans, when present, each as short counts. The rest is `codecop coverage`."""
    s = one_line(cov)
    if checks := cov.get("quality_checks"):
        s += " · " + checks[0]["message"]
    ch = cov.get("checked") or {}
    c = ch.get("census")
    if c:
        e, d, f = c.get("entry") or {}, c.get("db") or {}, c.get("files") or {}
        s += (f" · census of {f.get('read', 0):,}/{f.get('total', 0):,} server files: entry points {e.get('found', 0):,}/{e.get('total', 0):,} "
              f"and statements {d.get('found', 0):,}/{d.get('total', 0):,} found by discovery")
    if (cov.get("frontend") or {}).get("checks_not_run_short"):
        s += " · " + cov["frontend"]["checks_not_run_short"]
    led = ch.get("ledger")
    if led:
        st, cd = led.get("statements") or {}, led.get("code") or {}
        if st.get("carried") or cd.get("carried"):
            s += f" · carried from earlier scans: {st.get('carried', 0):,} statements judged, {cd.get('carried', 0):,} files read"
    return s


def R_label(code: str) -> str:  # noqa: N802
    from . import coverage_reasons as R
    return R.get(code).label


def text_lines(cov: dict, previous: dict | None = None, settings: dict | None = None, width: int = 40) -> list[str]:
    """`codecop coverage` in the terminal."""
    n = cov["sites"] or 1
    head = f"Judged   {cov['judged_share']:.1f}% of {cov['sites']:,} query and write sites"
    if (app := cov.get("application")) and (app["sites"] != cov["sites"] or app["suspected"]):
        head += (f" · app and background tasks {app['judged_measured']:,}/{app['sites']:,} measured"
                 f" ({app['judged_measured_share']:.1f}%) · {cov['one_off']['sites']:,} one-off sites")
        if app["suspected"]:
            noun = "site" if app["suspected"] == 1 else "sites"
            head += f" · {app['suspected']:,} suspected {noun} included in app total"
    elif cov.get("runs_once"):
        head += (f" · {cov['app_judged_share']:.1f}% of the {cov['sites'] - cov['runs_once']:,} the app sends "
                 f"({cov['runs_once']:,} migration or seed statements judged by rule)")
    tail = []
    if previous and previous.get("judged_share") is not None:
        tail.append(f"previous scan {previous['judged_share']:.1f}%")
    if settings and settings.get("min_judged_share"):
        tail.append(f"check floor {settings['min_judged_share']:.1f}%")
    lines = []
    if cov.get("checked"):
        from .coverage_checked import text_lines as checked_lines
        lines += checked_lines(cov["checked"]) + [""]
    lines += [head + ("     " + " · ".join(tail) if tail else ""),
              f"         {cov['judged_measured_share']:.1f}% by measurement · {cov['judged_on_word_share']:.1f}% on the agent's word, catalog or rule (runs once)"]
    for label, key in (("Reads", "reads"), ("Writes", "writes")):
        v = cov.get(key)
        if not v or not v.get("sites"):
            continue
        ku = f" (incl. {v['kind_unknown']:,} of unknown kind)" if v.get("kind_unknown") else ""
        lines.append(f"{label:<9}{v['judged_share']:.1f}% judged of {v['sites']:,}{ku} · {v['judged_measured_share']:.1f}% by measurement"
                     f" · unknown {v['unknown_share']:.1f}% · known, not judged {v['known_not_judged_share']:.1f}%")
        top = list(v.get("unknown_by_reason", {}).items())[:3] + list(v.get("not_judged_by_reason", {}).items())[:3]
        if top:
            lines.append("         " + ", ".join(f"{R_label(k).lower()} {c:,}" for k, c in sorted(top, key=lambda kv: -kv[1])))
    p = cov.get("production")
    if p:
        se, sb = p["share_executions"], p["share_read_bytes"]
        lines.append(f"         {se['outcome']:.1f}% of production executions · {sb['outcome']:.1f}% of bytes read "
                     f"({se['judged_measured']:.1f}% · {sb['judged_measured']:.1f}% measured)   "
                     + ", ".join(f"{e['engine']}" + (f" {e['window_hours']} h" if e.get('window_hours') else "") for e in p["engines"]))
    lines.append("")
    for step in cov["funnel"]:
        bar = "█" * max(0, round(width * step["sites"] / n))
        lost = step.get("lost") or []
        lost_n = sum(x["sites"] for x in lost)
        extra = ""
        if lost:
            extra = f"  -{lost_n:,} " + ", ".join(f"{x['label'].lower()} {x['sites']:,}" for x in lost[:3])
        if step["stage"] == "outcome":
            o = cov["outcomes"]
            extra += (" · " if extra else "  ") + (f"improved {o['improved']:,} · another fix {o['needs_another_fix']:,} · nothing to gain "
                                                    f"{o['nothing_to_gain_measured'] + o['nothing_to_gain_catalog'] + o['nothing_to_gain_agent'] + o.get('nothing_to_gain_runs_once', 0):,}")
        lines.append(f"{step['label']:<20}{step['sites']:>7,}  {bar:<{width}}{extra}")
    lines += ["", f"{'by how the SQL comes to exist':<36}{'sites':>7}{'judged':>8}{'measured':>10}"]
    for m in cov["by_mechanism"]:
        lines.append(f"  {m['label'][:34]:<34}{m['sites']:>7,}{m['judged_share']:>7.0f}%{m['judged_measured']:>10,}")
    lines += ["", f"{'could not be judged':<52}{'sites':>7}  next step"]
    for r in cov["not_judged"]:
        lines.append(f"  {r['label'][:50]:<50}{r['sites']:>7,}  {r['next_step']}")
    lo = cov["left_out"]
    if lo.get("sites"):
        lines += ["", "left out of the sites, counted apart: " + ", ".join(f"{k.replace('_', ' ')} {v:,}" for k, v in lo.items() if k != "sites")]
    for issue in cov.get("quality_checks") or []:
        lines.append("Check scan assumptions · " + issue["message"])
    md = cov["missed_by_discovery"]
    if not md["counted"]:
        lines.append("sites discovery missed were not counted: the repository is not on this machine (pass --repo)")
    return lines
