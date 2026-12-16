"""Stage 2, rank: the developer's coding agent picks the candidates worth benchmarking.

Cheap heuristics build a shortlist first, so the agent spends tokens on judging
and on making queries runnable, not on reading every call site.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path

from . import __version__, engines
from .agent import AgentError, AgentRunner, billing

FLAG_WEIGHT = {"in_loop": 3.0, "no_filter": 3.0, "final": 2.0, "select_star": 2.0, "offset_paging": 2.0, "leading_wildcard_like": 2.0}
LARGE_TABLE_HINT = re.compile(r"(log|event|request|call|history|audit|activity|metric|trace|message|finding)s?(_|$|\b)", re.I)
ONE_OFF_PATH = re.compile(r"(^|/)(scripts?|helper_scripts|tools?|migrations?|bench(marks?)?|examples?|legacy\w*|ci|deploy)/", re.I)
TEST_PATH = re.compile(r"(^|/)(tests?|testdata|fixtures)/|(^|/)test_|_test\.")
from .runsonce import RUNS_ONCE_PATH  # noqa: E402,F401  (code that runs once: migrations, seeds, backfills)
SYSTEM_TABLE = re.compile(r"^(system|information_schema)\.", re.I)


def load_prompt(name: str) -> str:
    return resources.files("codecop.prompts").joinpath(f"{name}.md").read_text()


def load_schema(name: str) -> dict:
    return json.loads(resources.files("codecop.schemas").joinpath(f"{name}.schema.json").read_text())


ROLE_WEIGHT = {"app": 1.0, "job": 0.5, "unknown": 0.0, "tooling": -3.0, "script": -3.0, "migration": -4.0}
ORIGIN_WEIGHT = {"http": 2.5, "workflow": 2.0, "activity": 2.0, "job": 2.0, "consumer": 2.0, "main": 0.0, "cli": -1.0}
RECURRING = ("workflow", "activity", "job", "consumer")
PATH_KINDS = ("http",) + RECURRING        # entry points that make a query part of a request path or of recurring work
# app: every query of app and job code (request paths and recurring work first; scripts, tooling, migrations and tests
# stay out): the default of `codecop scan`. paths: only queries on a request path. all: scripts and tooling too. top: the best
# --shortlist in one call (kept for debugging).
DEPTHS = ("top", "paths", "app", "all")
APP_ROLES = ("app", "job", "unknown")
# The first-run priors of the one run budget (budget.py, `[agent]` in codecop.toml: items_per_call.rank, concurrency,
# cost_per_item_usd_low/high, seconds_per_call_low/high, min_call_usd). The settings decide; these are their defaults.
BATCH_SIZE = 40                           # queries per agent call
CONCURRENCY = 6                           # agent calls at a time
COST_PER_QUERY_USD = (0.03, 0.06)         # a rough prior per query
SECONDS_PER_BATCH = (45, 320)
MIN_BATCH_BUDGET_USD = 0.5                # below this a batch is not started: it could not finish
# the rejection codes that say why (prompts/rank.md); `other` says only that the agent gave prose
REJECTION_CODES = ("small_table", "already_cheap", "duplicate", "one_off", "unresolved_sql", "other_engine", "cached")
# The prompt shows each query's SQL up to this many characters (`[rank] max_sql_chars` in codecop.toml). Before it was a
# setting the cut was LEGACY_MAX_SQL_CHARS: a rank.json that does not record its cut was made with that one.
MAX_SQL_CHARS = 60_000
LEGACY_MAX_SQL_CHARS = 1800
RANK_DEFAULTS = {"max_sql_chars": MAX_SQL_CHARS}
# Skipped by rule before the agent is paid, with a real catalog and a real workload matched to the call site (skip_rules).
# A statement is skipped only when its measured total load is negligible: a cheap statement or one on tiny tables that
# runs so often it is a large share of all bytes read is never skipped (it goes to the agent; `heavy_by_count`).
SKIP_DEFAULTS = {
    "skip_by_rule": True,                     # false: every query goes to the agent, as before
    "cheap_max_bytes_per_run": 1_048_576,     # already_cheap: a mean run reads at most this many bytes ...
    "cheap_max_share": 0.01,                  # ... and the statement is under this share of all bytes read
    "small_table_max_rows": 10_000,           # small_table: every table it reads has at most this many rows (catalog) ...
    "small_table_max_bytes": 67_108_864,      # ... and at most this many bytes on disk ...
    "small_table_max_share": 0.01,            # ... and the statement is under this share of all bytes read
}


def rank_settings(config: dict | None) -> dict:
    """The `[rank]` table of codecop.toml over the defaults. max_sql_chars must be a whole number above zero; the skip floors
    numbers of zero or more (zero turns that rule off), skip_by_rule true or false."""
    out = {**RANK_DEFAULTS, **SKIP_DEFAULTS}
    for key in RANK_DEFAULTS:
        value = (config or {}).get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"rank.{key} must be a whole number above zero.")
        out[key] = int(value)
    for key, default in SKIP_DEFAULTS.items():
        value = (config or {}).get(key)
        if value is None:
            continue
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise ValueError(f"rank.{key} must be true or false.")
        elif isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ValueError(f"rank.{key} must be a number of zero or more.")
        out[key] = value
    return out


def _catalog_table(real: dict[str, dict], name: str, engine: str) -> dict | None:
    """The catalog entry of a table a call site names (`events`, `db.events`, `public.users`, `audit.log`)."""
    clean = str(name or "").replace('"', "").replace("`", "")
    short = clean.split(".")[-1]
    if engine == "clickhouse":
        return real.get(short)
    return real.get(clean) or (real.get(short) if clean.count(".") == 0 or clean.lower().startswith("public.") else None)


def skip_rule(item: dict, real: dict[str, dict], engine: str, settings: dict) -> dict | None:
    """The rejection a query gets by rule, or None when it goes to the agent. Needs the call site's measured load (a sure
    match: exact, template or tag; never a piece of a longer statement, whose own cost is not known)."""
    m = item.get("measured")
    if not settings.get("skip_by_rule", True) or not m or m.get("located") or m.get("match") not in ("exact", "template", "tag"):
        return None
    if re.search(r"«[^»]*»|…|\{\{.*?\}\}|\{%.*?%\}", item.get("sql") or "", re.S) or item.get("resolution") in ("template", "unresolved", "parameter"):
        return None         # SQL assembled at run time: its statement as production ran it is `codecop observe`'s (observed._scope)
    share = float(m.get("share_of_read_bytes") or 0)
    per_run = m.get("bytes_read_per_run")
    load = {"share_of_read_bytes": round(share, 6), "read_bytes": int(m.get("read_bytes") or 0), "executions": int(m.get("executions") or 0),
            **({"bytes_read_per_run": round(float(per_run))} if per_run is not None else {})}
    tables = [(t, _catalog_table(real, t, engine)) for t in item.get("tables") or []]
    known = [(t, e) for t, e in tables if e is not None and e.get("rows") is not None]
    small_rows, small_bytes, small_share = (float(settings[k]) for k in ("small_table_max_rows", "small_table_max_bytes", "small_table_max_share"))
    if tables and len(known) == len(tables) and small_share > 0 and share < small_share \
            and all(int(e.get("rows") or 0) <= small_rows and int(e.get("bytes_on_disk") or 0) <= small_bytes for _, e in known):
        biggest = max(int(e.get("rows") or 0) for _, e in known)
        return {"id": item["id"], "code": "small_table", "by_rule": True,
                "detail": f"skipped by rule before the agent: every table it reads has at most {biggest:,} rows (catalog), and it is "
                          f"{share:.3%} of all bytes read (floors: rank.small_table_max_rows {small_rows:,.0f}, rank.small_table_max_share {small_share:g})",
                "evidence": {**load, "table_rows": {t: int(e.get("rows") or 0) for t, e in known},
                             "table_bytes": {t: int(e.get("bytes_on_disk") or 0) for t, e in known},
                             "floors": {k: settings[k] for k in ("small_table_max_rows", "small_table_max_bytes", "small_table_max_share")}},
                "file": item.get("file", ""), "line": item.get("line", 0)}
    cheap_bytes, cheap_share = float(settings["cheap_max_bytes_per_run"]), float(settings["cheap_max_share"])
    if per_run is not None and cheap_share > 0 and cheap_bytes > 0 and share < cheap_share and float(per_run) <= cheap_bytes:
        return {"id": item["id"], "code": "already_cheap", "by_rule": True,
                "detail": f"skipped by rule before the agent: a mean run reads {float(per_run):,.0f} bytes and it is {share:.3%} of all bytes "
                          f"read (floors: rank.cheap_max_bytes_per_run {cheap_bytes:,.0f}, rank.cheap_max_share {cheap_share:g})",
                "evidence": {**load, "floors": {k: settings[k] for k in ("cheap_max_bytes_per_run", "cheap_max_share")}},
                "file": item.get("file", ""), "line": item.get("line", 0)}
    return None


def skip_rules(items: list[dict], facts, engine: str, settings: dict | None) -> tuple[list[dict], list[dict]]:
    """(the queries that go to the agent, the rejections by rule). Nothing is skipped without a real catalog and workload."""
    if not facts or not items:
        return items, []
    cfg = {**SKIP_DEFAULTS, **(settings or {})}
    real = facts.tables(engine)
    kept, skipped = [], []
    for item in items:
        got = skip_rule(item, real, engine, cfg)
        (skipped.append(got) if got else kept.append(item))
    return kept, skipped


def sql_cut_of(rank: dict | None) -> int:
    """The length at which the prompt of a stored rank.json cut each query's SQL."""
    return int((rank or {}).get("max_sql_chars") or LEGACY_MAX_SQL_CHARS)


def site_role(site: dict) -> str:
    """The role discover (or the agent) gave the site; a path guess for inventories that predate roles. A migration, seed
    or backfill file is "migration" whatever an area verdict said: it runs once."""
    if site.get("role") != "test" and not site.get("is_test") and RUNS_ONCE_PATH.search(site.get("file") or ""):
        return "migration"
    if site.get("role"):
        return site["role"]
    if site.get("is_test"):
        return "test"
    return "script" if ONE_OFF_PATH.search(site["file"]) else "unknown"


def value_score(site: dict) -> float:
    """What a fix here is worth: request paths first, recurring work next, one-off code last."""
    kinds = {o.get("kind") for o in site.get("origins") or []}
    best = max((ORIGIN_WEIGHT.get(k, 0.0) for k in kinds), default=0.0)
    return ROLE_WEIGHT.get(site_role(site), 0.0) + best


def score(site: dict, same_sql: int, table_refs: Counter) -> float:
    s = sum(FLAG_WEIGHT.get(f, 0.0) for f in site["flags"]) + value_score(site)
    sql = site["sql"] or ""
    if re.search(r"\bJOIN\b", sql, re.I):
        s += 1.0
    if re.search(r"\bGROUP\s+BY\b", sql, re.I):
        s += 0.5
    if any(LARGE_TABLE_HINT.search(t.split(".")[-1]) for t in site["tables"]):
        s += 2.0
    # tables many call sites read are more likely to be central and large
    s += min(max((table_refs[t] for t in site["tables"]), default=0) / 40.0, 2.0)
    s += min(same_sql - 1, 3) * 0.5
    if site["known_sink"]:
        s += 0.5
    s += engines.get(site["engine"]).score_bonus(site)
    return round(s, 2)


def in_paths(site: dict, paths: list[str] | None) -> bool:
    return not paths or any(site["file"].startswith(p.rstrip("/") + "/") or site["file"] == p for p in paths)


def eligible(site: dict, engine: str, paths: list[str] | None = None) -> bool:
    """A read of a real table on the ranked engine, outside test code: what the shortlist is drawn from.

    The engine has a say: SQL plainly written for another database, or a read it does not benchmark, is not eligible."""
    return bool(
        site["engine"] == engine and site["statement"] == "select" and site["sql"] and not site["is_test"]
        and site_role(site) != "test" and site["tables"] and not all(SYSTEM_TABLE.match(t) for t in site["tables"])
        and not engines.get(engine).skip_reason(site["sql"]) and not engines.get(engine).site_skip_reason(site)
        and in_paths(site, paths))


def on_request_path(site: dict) -> bool:
    """App or job code that an HTTP route, workflow, activity, scheduled job or consumer reaches.

    Read from the origins discover kept (the nearest few per site), so a site whose only route is further
    away than its five nearest entry points is missed."""
    return site_role(site) in ("app", "job") and any(o.get("kind") in PATH_KINDS for o in site.get("origins") or [])


def queries(inventory: dict, engine: str, paths: list[str] | None = None, depth: str = "top",
            facts=None) -> tuple[list[dict], int]:
    """Every distinct SELECT of one engine, best first, one item per distinct SQL, and the number of call sites.

    depth `paths` keeps the queries with a call site on a request path; `app` the queries with a call site in app or job
    code (or code of no known role); `top` and `all` keep every one.
    An item is its best call site plus `locations`, the other call sites that send the same SQL.

    With `facts` (the real workload matched to call sites) the order is measured, not guessed: queries with
    real load first, by total bytes read; then queries nothing was measured for, those on a request path or recurring
    work first, each by the static score; last the queries that were measured and found negligible."""
    selects = [c for c in inventory["call_sites"] if eligible(c, engine, paths)]
    by_id = {c["id"]: c for c in selects}
    by_sql: dict[str, list[dict]] = {}
    for c in selects:
        by_sql.setdefault(c["sql_hash"], []).append(c)
    table_refs = Counter(t for c in selects for t in c["tables"])
    load = facts.site_load(engine, located=True) if facts else {}
    negligible = getattr(facts, "negligible_share", 0.0001)
    ranked = []
    for group in by_sql.values():
        pool = ([c for c in group if on_request_path(c)] if depth == "paths" else
                [c for c in group if site_role(c) in APP_ROLES] if depth == "app" else group)
        if not pool:
            continue
        best = max(pool, key=lambda c: (c["known_sink"], c["kind"] == "call", len(c["flags"])))
        others = [{"id": c["id"], "file": c["file"], "line": c["line"], "symbol": c.get("symbol", ""), "role": site_role(c),
                   "origins": c.get("origins") or [], "origin_count": c.get("origin_count", 0)} for c in group if c is not best]
        item = {**best, "score": score(best, len(group), table_refs), "same_sql_sites": len(group), "locations": others,
                "on_path": any(on_request_path(c) for c in group)}
        measured = [load[c["id"]] for c in group if c["id"] in load]
        if measured:
            # the sites of one group send the same SQL, so they matched the same real statements: take the row once
            item["measured"] = max(measured, key=lambda r: r["read_bytes"])
            item["measured_text"] = facts.load_text(engine, item["measured"])
        ranked.append(item)

    for item in ranked:
        # the free baseline pass measured it (no production heat): rows read beyond what it returns, its cost over the floor
        ex = [c.get("measured_excess") for c in [item] + [by_id.get(o["id"], {}) for o in item["locations"]] if c.get("measured_excess") is not None]
        item["measured_excess"] = max(ex) if ex else None

    def band(c: dict) -> tuple:
        m = c.get("measured")
        if m is None:
            ex = c.get("measured_excess")
            # request paths first; within them the measured cost over the floor, then hand-written SQL before ORM calls
            return (1, 0 if c.get("on_path") else 1, -(ex or 0), 1 if c.get("resolution") == "orm" else 0)
        return (2, 0, 0, 0) if m["share_of_read_bytes"] < negligible else (0, -m["read_bytes"], 0, 0)

    ranked.sort(key=lambda c: (*band(c), -c["score"], c["file"], c["line"]))
    return ranked, len(selects)


def shortlist(inventory: dict, engine: str, size: int, paths: list[str] | None = None) -> tuple[list[dict], int]:
    """The `size` best SELECT call sites for one engine, one per distinct SQL."""
    ranked, total = queries(inventory, engine, paths, "top")
    return ranked[:size], total


def make_batches(items: list[dict], size: int = BATCH_SIZE) -> list[list[dict]]:
    """Split into batches of about `size`, queries on the same tables together, so the agent reads each
    table's definition and callers once. The busiest tables come first."""
    if not items:
        return []
    refs = Counter(t for c in items for t in set(c["tables"]))

    def anchor(c: dict) -> str:
        return max(c["tables"], key=lambda t: (refs[t], t))

    ordered = sorted(items, key=lambda c: (-refs[anchor(c)], anchor(c), -c["score"], c["file"], c["line"]))
    count = math.ceil(len(ordered) / max(size, 1))
    per = math.ceil(len(ordered) / count)
    return [ordered[i:i + per] for i in range(0, len(ordered), per)]


@dataclass
class Plan:
    depth: str
    engine: str
    paths: list[str]
    batches: list[list[dict]]
    select_sites: int           # eligible SELECT call sites of the engine
    unique_queries: int         # distinct SQL among them
    max_sql_chars: int = MAX_SQL_CHARS      # the prompt shows each query's SQL up to this length
    focus: str = ""                         # `join`: only the join statements CodeCop flagged, their facts in the prompt
    skipped: list = field(default_factory=list)     # rejections by rule (skip_rules): not shown to the agent
    skipped_in_scope: int = 0               # how many of them the plan would have sent without the rule
    refilled: bool = False                  # depth top: their places in the shortlist went to the next queries
    batch_size: int = BATCH_SIZE
    cached: list = field(default_factory=list)      # (query, stored verdict): answered before, not asked again (verdicts.py)
    unasked: list = field(default_factory=list)     # queries left out to stay within the run budget: not asked yet
    keys: dict = field(default_factory=dict)        # query id -> its verdict key
    cache_ready: bool = False
    pool: tuple | None = None                       # (batches, unasked) as planned, before the stored verdicts were taken out
    per_query_usd: tuple = COST_PER_QUERY_USD       # the estimate per query: the ledger's learned cost, else the prior

    def cut_items(self) -> list[dict]:
        """The queries whose SQL is longer than the prompt shows: the agent sees only the start of them."""
        return [c for c in self.items if len((c.get("sql") or "").strip()) > self.max_sql_chars]

    @property
    def items(self) -> list[dict]:
        return [c for batch in self.batches for c in batch]

    def estimate(self, concurrency: int = CONCURRENCY) -> dict:
        """A cost and time range from a rough prior per query, or the
        repository's own cost per query once its ledger has one (`per_query_usd`). Queries answered before cost nothing."""
        n = len(self.items)
        waves = math.ceil(len(self.batches) / max(concurrency, 1))
        lo, hi = self.per_query_usd
        return {"queries": n, "sites": sum(c["same_sql_sites"] for c in self.items), "batches": len(self.batches),
                "cost_low_usd": round(n * lo, 2), "cost_high_usd": round(n * hi, 2),
                "seconds_low": waves * SECONDS_PER_BATCH[0], "seconds_high": waves * SECONDS_PER_BATCH[1],
                "answered_before": len(self.cached), "not_asked": len(self.unasked),
                **self.skip_estimate()}

    def skip_estimate(self) -> dict:
        """The queries the rule kept from the agent and what they would have cost at the per-query estimate. With depth
        top the shortlist keeps its size (the next queries take their places), so nothing is saved, only spent better."""
        saved = 0 if self.refilled else self.skipped_in_scope
        return {"skipped_by_rule": self.skipped_in_scope, "skipped_codes": dict(Counter(r["code"] for r in self.skipped)),
                "refilled": self.refilled,
                "skipped_cost_low_usd": round(self.skipped_in_scope * COST_PER_QUERY_USD[0], 2),
                "skipped_cost_high_usd": round(self.skipped_in_scope * COST_PER_QUERY_USD[1], 2),
                "saved_low_usd": round(saved * COST_PER_QUERY_USD[0], 2), "saved_high_usd": round(saved * COST_PER_QUERY_USD[1], 2)}


def plan(inventory: dict, engine: str, *, depth: str = "paths", shortlist_size: int = BATCH_SIZE,
         paths: list[str] | None = None, batch_size: int = BATCH_SIZE, facts=None, max_sql_chars: int = MAX_SQL_CHARS,
         skip_settings: dict | None = None) -> Plan:
    """What the rank stage will show the agent. `top`: the best `shortlist_size` queries in one call (the
    behaviour before depths existed). `paths`: every query on a request path. `all`: every query.

    With `facts`, queries the real workload shows to be negligible are rejected by rule first (skip_rules; `skip_settings`
    are the `[rank]` floors) and never shown to the agent. With `top` their places go to the next queries."""
    if depth not in DEPTHS:
        raise ValueError(f"depth must be one of {', '.join(DEPTHS)}")
    everything, select_count = queries(inventory, engine, paths, "all", facts)
    if depth == "top":
        in_scope = everything[:shortlist_size]
        kept, skipped = skip_rules(everything, facts, engine, skip_settings)
        batches = [kept[:shortlist_size]] if kept else []
        # the rejections recorded are those among the queries up to the last one sent: the rest were never in reach
        sent = {c["id"] for c in batches[0]} if batches else set()
        last = max((i for i, c in enumerate(everything) if c["id"] in sent), default=len(in_scope) - 1)
        reach = {c["id"] for c in everything[:max(last + 1, len(in_scope))]}
        skipped = [r for r in skipped if r["id"] in reach]
    else:
        in_scope = everything if depth == "all" else queries(inventory, engine, paths, depth, facts)[0]
        kept, skipped = skip_rules(in_scope, facts, engine, skip_settings)
        batches = value_batches(kept, batch_size)
    gone = {r["id"] for r in skipped}
    within = sum(1 for c in in_scope if c["id"] in gone)
    return Plan(depth, engine, list(paths or []), batches, select_count, len(everything), max(int(max_sql_chars), 1),
                skipped=skipped, skipped_in_scope=within, refilled=depth == "top" and within > 0, batch_size=batch_size)


def value_batches(items: list[dict], size: int = BATCH_SIZE) -> list[list[dict]]:
    """make_batches, with the batches in the order of their most valuable query (`items` come best first): a run stopped
    by its budget leaves the least valuable batches unasked."""
    pos = {c["id"]: i for i, c in enumerate(items)}
    return sorted(make_batches(items, size), key=lambda b: min(pos[c["id"]] for c in b))


def restrict(plan: Plan, keep: set[str]) -> Plan:
    """The plan with only the queries `keep` names asked; the others are listed as not asked yet (`unasked`)."""
    items = [c for c in plan.items if c["id"] in keep]
    plan.unasked = plan.unasked + [c for c in plan.items if c["id"] not in keep]
    plan.batches = value_batches(items, plan.batch_size) if plan.depth != "top" else ([items] if items else [])
    return plan


# ---- per-statement verdicts (verdicts.py) ---------------------------------------------------------------------------

def rank_prompt_version(engine: str, focus: str = "") -> str:
    """The prompt version of a rank question: the engine's template and output schema (and the join focus text)."""
    from . import verdicts
    eng = engines.get(engine)
    parts = [load_prompt(eng.rank_prompt), json.dumps(eng.rank_schema(load_schema("rank_output")), sort_keys=True)]
    if focus == "join":
        from .joins import FOCUS_TEXT
        parts.append(FOCUS_TEXT)
    elif focus == "assembled":
        from .assemble import FOCUS_TEXT
        parts.append(FOCUS_TEXT)
    return verdicts.prompt_version(*parts)


def item_key(c: dict, engine: str, version: str, fps: dict, prompt_version: str, max_sql_chars: int = MAX_SQL_CHARS) -> str:
    from . import verdicts
    extra = []
    if c.get("join_note"):
        extra.append("join:" + hashlib.sha256(c["join_note"].encode()).hexdigest()[:12])
    if len((c.get("sql") or "").strip()) > max_sql_chars:
        extra.append(f"sql<={max_sql_chars}")
    return verdicts.key("rank", c.get("sql_hash") or c["id"], c.get("tables") or [], fps, engine, version, prompt_version, ";".join(extra))


def _defs_for(cand: dict, definitions: list[dict], engine: str) -> list[dict]:
    want = {canonical_table(t, engine) for t in cand.get("tables") or []}
    return [d for d in definitions if canonical_table(d.get("name", ""), engine) in want and d.get("source") != "real catalog"]


def migrate_batches(store, out_dir: Path | None, items: list[dict], keys: dict[str, str], engine: str, focus: str = "") -> int:
    """Read the per-batch answers an older out dir kept (rank_batches/batch-*.json) into per-statement verdicts, once per
    statement: a candidate or a rejection the batch gave for a query whose SQL is unchanged, to the same question (a
    focused batch only for a focused plan). Batch files written since verdicts exist are not read: their answers are in
    the store already. Batch files are kept."""
    store_dir = (out_dir / "rank_batches") if out_dir else None
    if not store_dir or not store_dir.is_dir():
        return 0
    by_id = {c["id"]: c for c in items}
    by_hash: dict[str, dict] = {}
    for c in items:
        by_hash.setdefault(c.get("sql_hash") or "", c)
    files = [d for d in (_read_json(p, None) for p in sorted(store_dir.glob("batch-*.json"))) if isinstance(d, dict) and d.get("status") == "done"]
    moved = 0
    for data in sorted(files, key=lambda d: d.get("finished_at", "")):
        flavor = str((data.get("question") or {}).get("flavor") or "")
        if data.get("verdicts") or (("focus=" in flavor) != bool(focus)) or (focus and f"focus={focus}" not in flavor):
            continue
        out = data.get("output") or {}
        hashes = data.get("sql_hashes") or {}
        cands = {c.get("id"): c for c in out.get("candidates") or [] if c.get("id")}
        rejs = {r.get("id"): r for r in out.get("rejected") or [] if r.get("id")}
        defs = list(out.get("table_definitions") or [])
        for sid in data.get("ids") or []:
            h = hashes.get(sid)
            c = by_hash.get(h) if h else by_id.get(sid)
            if c is None:
                continue
            k = keys.get(c["id"])
            if not k or store.get(k):
                continue
            if sid in cands:
                rec = {"answer": "candidate", "candidate": cands[sid], "definitions": _defs_for(cands[sid], defs, engine)}
            elif sid in rejs:
                rec = {"answer": "rejected", "rejection": rejs[sid]}
            else:
                continue            # the batch said nothing about it (it was capped at --top): asked again
            store.put(k, {"kind": "rank", "id": sid, "sql_hash": c.get("sql_hash", ""), "tables": c.get("tables") or [], **rec,
                          "migrated_from": data.get("key", ""), "at": data.get("finished_at", ""),
                          "engine_version": data.get("engine_version", "")}, save=False)
            moved += 1
    if moved:
        store.save()
    return moved


def prepare_cache(plan: Plan, inventory: dict, out_dir: Path | None, *, engine_version: str, facts=None, fresh=False,
                  store=None, full_inventory: dict | None = None):
    """Take the queries answered before out of the plan (`plan.cached`) and batch only the rest. `fresh`: True asks again
    about every query, a set about the queries it names (finding label, call-site id or path prefix). Returns the store."""
    from . import verdicts
    if store is None:
        store = verdicts.Store(out_dir)
    if plan.cache_ready:
        return store
    plan.pool = ([list(b) for b in plan.batches], list(plan.unasked))     # run_plan puts the plan back as it was planned
    engine = plan.engine
    fps = verdicts.table_fingerprints(full_inventory or inventory, facts, engine)
    pv = rank_prompt_version(engine, plan.focus)
    items = plan.items + plan.unasked
    plan.keys = {c["id"]: item_key(c, engine, engine_version, fps, pv, plan.max_sql_chars) for c in items}
    migrate_batches(store, out_dir, items, plan.keys, engine, plan.focus)
    labels = {}
    if out_dir:
        labels.update({k: v for k, v in _read_json(out_dir / "rank_batches" / "labels.json", {}).items() if isinstance(v, str)})
        earlier = _read_json(out_dir / "rank.json", {}) or {}
        labels.update({c["id"]: c["finding"] for c in earlier.get("candidates") or [] if c.get("id") and c.get("finding")})
    hits, misses = [], []
    for c in plan.items:
        v = store.get(plan.keys[c["id"]])
        if v and v.get("answer") in ("candidate", "rejected") and not verdicts.wants_fresh(
                fresh, ref=c["id"], label=labels.get(c["id"], ""), file=c.get("file", "")):
            hits.append((c, v))
        else:
            misses.append(c)
    plan.cached = hits
    plan.batches = value_batches(misses, plan.batch_size) if plan.depth != "top" else ([misses] if misses else [])
    plan.cache_ready = True
    return store


def _format_tables(inventory: dict, engine: str, names: set[str]) -> str:
    lines = []
    for t in inventory["tables"]:
        unnamed = t["name"].startswith("?")
        if not unnamed and t["name"].split(".")[-1] not in names:
            continue
        # a definition with a run-time name may be one of the tables the shortlist reads: show the
        # ones from application code so the agent can match them, skip test scaffolding
        if unnamed and (TEST_PATH.search(t["defined_at"][0]) or t["engine"] in ("Memory", "Null") or len(t["columns"]) < 4):
            continue
        if (engine == "clickhouse") != bool(t["engine"]):
            continue          # MergeTree-family definitions for ClickHouse, plain SQL tables for every other engine
        cols = ", ".join(f"{c['name']} {c['type']}" for c in t["columns"][:60])
        if len(t["columns"]) > 60:
            cols += f", … ({len(t['columns']) - 60} more)"
        name = t["name"] if not t["name"].startswith("?") else "(name built at run time)"
        parts = [f"- {name} [{t['defined_at'][0]}]"] + ([f"ENGINE {t['engine']}({t['engine_args']})"] if t["engine"] else [])
        if t["partition_by"]:
            parts.append(f"PARTITION BY {t['partition_by']}")
        if t["order_by"]:
            parts.append(f"ORDER BY {t['order_by']}")
        lines.append(" ".join(parts) + f"\n  columns: {cols}")
    return "\n".join(lines) or "(none found)"


def _origins_text(site: dict, limit: int = 3) -> str:
    origins = site.get("origins") or []
    if not origins:
        return "(no entry point found statically)"
    text = "; ".join(f"{o['kind']} {o['name']} ({o.get('hops', '?')} hops)" for o in origins[:limit])
    more = (site.get("origin_count") or len(origins)) - min(len(origins), limit)
    return text + (f"; +{more} more" if more > 0 else "")


def _locations_text(item: dict, limit: int = 4) -> str:
    """The other call sites that send the same SQL: the agent sees the query once, with every place it runs from."""
    others = item.get("locations") or []
    if not others:
        return ""
    lines = [f"  - {o['file']}:{o['line']} ({o['role']}) reached from: {_origins_text(o, 2)}" for o in others[:limit]]
    if len(others) > limit:
        lines.append(f"  - and {len(others) - limit} more")
    return "also sent from:\n" + "\n".join(lines) + "\n"


def _format_known(definitions: list[dict]) -> str:
    if not definitions:
        return "(none yet)"

    def head(d: dict) -> str:
        if d.get("source") != "real catalog":
            return f"### {d['name']}"
        note = f"\n{d['note']}" if d.get("note") else ""
        return f"### {d['name']} (real: read from the database catalog; exact, never return or change it){note}"
    return "\n\n".join(f"{head(d)}\n```sql\n{d['create_sql'].strip()}\n```" for d in definitions)


def _format_shortlist(items: list[dict], max_sql: int = MAX_SQL_CHARS) -> str:
    out = []
    for c in items:
        sql = c["sql"].strip()
        if len(sql) > max_sql:
            sql = sql[:max_sql] + f"\n… ({len(sql) - max_sql:,} more characters, cut at {max_sql:,} by CodeCop (rank.max_sql_chars): read the file)"
        out.append(
            f"### {c['id']}\n"
            f"location: {c['file']}:{c['line']}  function: {c['symbol'] or '(module level)'}  via: {c['sink'] or '(string)'}\n"
            f"role: {site_role(c)}  reached from: {_origins_text(c)}\n{_locations_text(c)}"
            f"resolved: {c['resolution']}  flags: {', '.join(c['flags']) or 'none'}  same SQL at {c['same_sql_sites'] - 1} other site(s)\n"
            + (f"{c['measured_text']}\n" if c.get("measured_text") else "")
            + _path_and_use_text(c)
            + (f"{c['join_note']}\n" if c.get("join_note") else "") +
            f"tables: {', '.join(c['tables'])}\n```sql\n{sql}\n```"
        )
    return "\n\n".join(out)


USE_WORDS = {"exists": "only tests whether there is a row", "at_least": "only tests whether there are at least n rows",
             "length": "only counts the rows", "sample": "keeps a random sample of the rows", "value": "uses the values",
             "returned_no_caller": "hands it on (no caller found)", "unused": "does not use it"}


def _path_and_use_text(c: dict) -> str:
    """What the inventory knows besides the SQL: the free pass's measured baseline (at the largest scale it ran), the loop
    the path runs it in, what the callers do with the result, and what the statement-shape rules measured."""
    lines = []
    m = c.get("measured_baseline")
    if m:
        lines.append(f"measured (free baseline pass, largest scale): read {m.get('read_rows', 0):,} rows / {m.get('read_bytes', 0):,} bytes, "
                     f"returned {m.get('result_rows', 0):,} rows")
    loop = c.get("loop_summary") or {}
    if loop:
        lines.append(f"runs in a loop: {loop.get('kind') or 'loop'} at {loop.get('file')}:{loop.get('line')} ({loop.get('hop', 0)} call(s) up)")
    uses = [u for u in (c.get("result_use") or {}).get("callers") or [] if u.get("use")]
    if uses:
        lines.append("result use: " + "; ".join(f"{u.get('file')}:{u.get('line')} {USE_WORDS.get(u['use'], u['use'])}"
                                                 + (f" (`{u['test'][:60]}`)" if u.get("test") else "") for u in uses[:3]))
    for n in c.get("shape_notes") or []:
        lines.append(f"shape measured: {n}")
    if c.get("ask_flags"):          # `[scan] ask = "flagged"` (askflags.py): why this statement is asked at all
        from .askflags import NONE_EXISTS
        lines.append(f"flagged by the free measurement: {', '.join(c['ask_flags'])}. Propose at most two variants that read less "
                     f"with the same rows; when none can, reject it with code `other` and a detail that starts `{NONE_EXISTS}` "
                     "and says why")
    return "".join(x + "\n" for x in lines)


def _fill(template: str, values: dict) -> str:
    """Replace {key} tokens. Not str.format: prompts contain literal braces such as {name:Type}."""
    for key, value in values.items():
        template = template.replace("{" + key + "}", str(value))
    return template


def build_prompt(inventory: dict, items: list[dict], select_count: int, engine: str, engine_version: str, top: int,
                 known: list[dict] | None = None, batch: tuple[int, int] | None = None, max_sql_chars: int = MAX_SQL_CHARS,
                 focus: str = "", notes: str = "") -> str:
    """`known`: table definitions earlier batches returned. `batch`: (number, of) when the run has several.
    `max_sql_chars`: each query's SQL is shown up to this length (`[rank] max_sql_chars`). `notes`: the learnings block
    (learnings.prompt_block), put after the template so it is not part of rank_prompt_version: a new note does not make a
    stored verdict be asked again."""
    names = {t.split(".")[-1] for c in items for t in c["tables"]}
    note = f"{len(items)} of {select_count} SELECT call sites, pre-filtered by static heuristics"
    if batch and batch[1] > 1:
        note = (f"batch {batch[0]} of {batch[1]}: {len(items)} distinct queries of {select_count} SELECT call sites, "
                "grouped so that queries on the same tables are together")
    eng = engines.get(engine)
    prompt = _fill(load_prompt(eng.rank_prompt), {
        "engine": eng.label,
        "context": eng.prompt_context(inventory, names),
        "engine_version": engine_version,
        "top": top,
        "tables": _format_tables(inventory, engine, names),
        "known_definitions": _format_known(known or []),
        "shortlist_note": note,
        "shortlist": _format_shortlist(items, max_sql_chars),
    })
    if focus == "join" or any(c.get("join_note") for c in items):
        from .joins import FOCUS_TEXT
        prompt += "\n" + FOCUS_TEXT
    if focus == "assembled":
        from .assemble import FOCUS_TEXT as ASSEMBLE_TEXT
        prompt += "\n" + ASSEMBLE_TEXT
    if notes:
        prompt += "\n" + notes
    return prompt


def canonical_table(name: str, engine: str = "clickhouse") -> str:
    """One spelling per table: the sandbox has a single database, so `default.t` and `t` (ClickHouse), or
    `public.t` and `t` (Postgres), are the same table."""
    return engines.get(engine).canonical_table(name)


DDL_NAME = r'(?:\[[^\]\r\n]+\]|"[^"\r\n]+"|`[^`\r\n]+`|\w+)'
CREATE_COLUMNS = re.compile(r"CREATE\s+(?:(?:GLOBAL\s+|LOCAL\s+)?(?:TEMP|TEMPORARY)\s+|UNLOGGED\s+|OR\s+REPLACE\s+)?TABLE\s+"
                            rf"(?:IF\s+NOT\s+EXISTS\s+)?((?:{DDL_NAME}\.)*{DDL_NAME})\s*(?:ON\s+CLUSTER\s+\S+\s*)?\(", re.I)
NOT_A_COLUMN = re.compile(r"^(INDEX|PROJECTION|CONSTRAINT|PRIMARY\s+KEY|UNIQUE|FOREIGN\s+KEY|CHECK|EXCLUDE|LIKE)\b", re.I)


def _columns(create_sql: str, name: str = "") -> tuple[int, dict[str, str]] | None:
    """Where the column list of a CREATE TABLE ends, and its columns as {name: 'name type ...'}. With `name`, the
    CREATE TABLE of that table: a script can create other tables before it (the agent's `orders` that began with a
    two-column `customers` was read as `customers`, and the merge dropped its columns)."""
    found = list(CREATE_COLUMNS.finditer(create_sql))
    if name:
        want = name.split(".")[-1].strip('`"[]').lower()
        found = [m for m in found if m.group(1).split(".")[-1].strip('`"[]').lower() == want] or found[:1]
    if not found:
        return None
    # Split at top-level commas while looking for the closing parenthesis. SQLite and SQL Server
    # bracket-quoted identifiers may themselves contain commas, spaces or parentheses.
    start = found[0].end()
    columns = {}
    depth, quote = 1, ""
    for i in range(start, len(create_sql)):
        c = create_sql[i]
        if quote:
            if c == quote:
                quote = ""
            continue
        if c in "'\"`[":
            quote = "]" if c == "[" else c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        if depth == 0 or (depth == 1 and c == ","):
            text = " ".join(create_sql[start:i].split())
            if text and not NOT_A_COLUMN.match(text):
                ident = re.match(DDL_NAME, text) if text[0] in '[`"' else None
                if text.startswith("'"):  # SQLite also accepts single-quoted column names in DDL
                    ident = re.match(r"'(?:[^']|'')+'", text)
                key = ident.group()[1:-1] if ident else text.split(" ", 1)[0]
                columns[key] = text
            if depth == 0:
                return i, columns
            start = i + 1
    return None


def merge_definitions(definitions: list[dict], engine: str = "clickhouse") -> list[dict]:
    """One definition per table from what several agent calls returned.

    Calls that ran at the same time each assemble a table from the queries they saw, so the same table
    comes back with different column sets. The definition copied from code wins, else the one with the
    most columns; columns only the others have are added to it. A column both have keeps the winner's type."""
    from .definitions import split
    groups: dict[str, list[dict]] = {}
    for d in split(definitions, engine)[0]:      # one CREATE TABLE per definition
        groups.setdefault(canonical_table(d["name"], engine), []).append(d)
    merged = []
    for name, group in groups.items():
        # a definition split out of another table's script is used only when that table has none of its own
        own = [d for d in group if not d.get("basis", "").startswith("split from")]
        group = own or group
        parsed = [(_columns(d["create_sql"], name), d) for d in group]
        best = max(parsed, key=lambda pd: (not pd[1].get("inferred"), len(pd[0][1]) if pd[0] else 0))
        out = {**best[1], "name": name}
        if best[0] is not None:
            end, have = best[0]
            added = {}
            for cols, d in parsed:
                if d is best[1] or cols is None:
                    continue
                for col, text in cols[1].items():
                    if col not in have and col not in added:
                        added[col] = text
            if added:
                sql = out["create_sql"]
                out["create_sql"] = sql[:end].rstrip() + "".join(f",\n    {text}" for text in added.values()) + "\n" + sql[end:]
                out["inferred"] = True
                out["basis"] = (out.get("basis", "") + f" Merged: {len(added)} columns added from other batches.").strip()
        # what a definition carries besides its column list (Postgres: the CREATE INDEX and CREATE TYPE statements of its script)
        sql, notes = engines.get(engine).merge_scripts(out["create_sql"], [d["create_sql"] for d in group if d is not best[1]])
        if notes:
            out["create_sql"], out["inferred"] = sql, True
            out["basis"] = (out.get("basis", "") + " Merged: " + ", ".join(notes) + " from other batches.").strip()
        merged.append(out)
    return merged


CONSTANT_OPS = ("eq", "in", "range", "like", "contains", "fts")       # a filter against a parameter or a literal


def unconfirmed_reasons(sql: str, tables: list[str], definitions: dict[str, dict], engine: str) -> tuple[list[str], list[str]]:
    """Why the computed access analysis does not support calling this query cheap: (reasons, tables that were checked).

    For each table of the query whose definition is known, from the definition and the SQL alone:
      - the table is partitioned and the query gives its partition key only through a join, or not at all: no
        partition can be ruled out when the query is planned, so every probe may visit every partition;
      - the table is reached by joins only and more than one index could serve them: which one runs depends on the
        planner's statistics, so "a primary-key lookup" is one of several plans, not a fact;
      - no index serves any of its filters or joins.
    An empty list means nothing here contradicts the rejection, not that the query is cheap."""
    eng = engines.get(engine)
    reasons, checked = [], []
    for name in tables:
        d = definitions.get(canonical_table(name, engine))
        if not d:
            continue
        try:
            a = eng.table_access(d["create_sql"], d["name"], sql, None)
        except Exception:       # a definition the access analysis cannot read is not evidence either way
            continue
        checked.append(d["name"])
        filters = a.get("filters") or []
        key = a.get("partition_by") or ""
        if key:
            columns = set(re.findall(r"[A-Za-z_]\w*", key))
            on_key = [f for f in filters if f["column"] in columns]
            if not any(f["op"] in CONSTANT_OPS for f in on_key):
                how = "only through a join" if any(f["op"] == "join" for f in on_key) else "not at all"
                reasons.append(f"{d['name']} is partitioned by {key} and the query gives the partition key {how}: "
                               "no partition can be ruled out when the query is planned")
        indexes = a.get("indexes")
        if indexes is not None and filters:
            usable = [ix for ix in indexes if ix.get("used_columns")]
            joins_only = not any(f["op"] in CONSTANT_OPS for f in filters)
            if not usable:
                reasons.append(f"no index of {d['name']} serves this query's filters or joins")
            elif joins_only and len({_leading(ix) for ix in usable}) > 1:      # a primary key and a unique index on it are one way in
                reasons.append(f"{d['name']} is reached by joins only and {len(usable)} indexes can serve them "
                               f"({', '.join(ix['name'] for ix in usable[:4])}): which one runs depends on the planner's statistics")
    return reasons, checked


def _leading(index: dict) -> str:
    """The first column of an index as a bare name: `"id" ASC` and `id` are the same way into the table."""
    return re.sub(r"\s+(?:ASC|DESC)\b.*$", "", str(index["columns"][0]), flags=re.I).strip().strip('"').lower()


def audit_rejections(rank: dict, inventory: dict | None) -> dict[str, dict]:
    """For every query the agent rejected as `already_cheap`: what the computed access analysis says against that.

    id -> {reasons, checked}. Only queries with at least one table whose definition is known are listed. Free and
    recomputed by the report, so it also covers a rank.json written before this check existed."""
    sites = {c["id"]: c for c in (inventory or {}).get("call_sites") or [] if c.get("id")}
    engine = rank["engine"]
    definitions = {canonical_table(d["name"], engine): d for d in rank.get("table_definitions") or []}
    out = {}
    for r in rank.get("rejected") or []:
        site = sites.get(r.get("id"))
        if r.get("code") != "already_cheap" or not site or not site.get("sql"):
            continue
        reasons, checked = unconfirmed_reasons(site["sql"], site.get("tables") or [], definitions, engine)
        if checked:
            out[r["id"]] = {"reasons": reasons, "checked": checked}
    return out


def cut_flavor(items: list[dict], max_sql_chars: int) -> str:
    """What the SQL cut adds to a batch's question. Nothing while every query fits under the cut used before it was a
    setting (a stored batch of short queries asked the same question); else the cut, so a batch whose agent saw only
    the start of a statement is not reused as if it had read all of it."""
    if max_sql_chars == LEGACY_MAX_SQL_CHARS or all(len((c.get("sql") or "").strip()) <= LEGACY_MAX_SQL_CHARS for c in items):
        return ""
    return f"sql<={max_sql_chars}"


def batch_key(items: list[dict], engine: str, engine_version: str, top: int, flavor: str = "") -> str:
    """Names a batch by what it asks, so --resume reuses a stored result only for the same question.

    The server version is not part of the question: it decides what the benchmark runs on, not which queries are
    worth benchmarking. `engine_version` is accepted and ignored, so changing it reuses every stored batch."""
    text = "\n".join([engine, str(top)] + ([flavor] if flavor else []) + sorted(c["id"] for c in items))
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def legacy_batch_key(items: list[dict], engine: str, engine_version: str, top: int, flavor: str = "") -> str:
    """The key batches were stored under while the version was part of it. Read only: a batch found under it is
    stored again under `batch_key`."""
    text = "\n".join([engine, engine_version, str(top)] + ([flavor] if flavor else []) + sorted(c["id"] for c in items))
    return hashlib.sha256(text.encode()).hexdigest()[:16]


# ---- what an out dir remembers between rank invocations -----------------------------------------------------------
# rank_batches/ledger.json   every agent call that was paid for, by invocation: a resume adds to it, so the cost of an
#                            out dir is the sum over all of them, not the cost of the batches the last result is made of
# rank_batches/labels.json   call-site id -> finding label: a query keeps its Q-number across resumes and re-runs

def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text()) if path.exists() else default
    except ValueError:
        return default


def load_ledger(store: Path | None, batch_files: list[dict]) -> dict:
    """The ledger, or one rebuilt from the batch files of an out dir that predates it (every stored batch was paid for once)."""
    ledger = _read_json(store / "ledger.json", None) if store else None
    if isinstance(ledger, dict) and isinstance(ledger.get("invocations"), list):
        return ledger
    calls = [{"kind": "batch", "key": d.get("key", ""), "cost_usd": float((d.get("agent") or {}).get("cost_usd") or 0),
              "at": d.get("finished_at", "")} for d in sorted(batch_files, key=lambda d: d.get("finished_at", ""))]
    return {"schema_version": 1, "invocations": ([{"at": calls[0]["at"], "note": "rebuilt from the stored batches: earlier invocations kept no ledger",
                                                   "calls": calls}] if calls else [])}


def ledger_total(ledger: dict) -> float:
    return round(sum(float(c.get("cost_usd") or 0) for inv in ledger.get("invocations") or [] for c in inv.get("calls") or []), 4)


def merge_earlier(candidates: list[dict], rejected: list[dict], definitions: list[dict], earlier: dict | None, inventory: dict,
                  engine: str, asked: set[str] | None = None) -> dict:
    """Keep what an earlier rank of the same queries found and this one did not. Changes the three lists in place.

    Two runs of an agent over the same commit do not return the same candidates or the same variants (one run proposed
    a useful rewrite, the next did not; one query was a candidate once and "already cheap" the next
    time). The benchmark decides what a variant is worth, so a variant proposed once is worth measuring:
      - an earlier candidate this run did not return is kept, with `carried_from` saying when it was found and what
        this run said about the query instead; a rejection of it is taken off the rejected list;
      - an earlier variant of a candidate both runs returned is added to it, marked `from_earlier_run`.
    Only for a query that is still the same: its call site is in the inventory with the same SQL. Returns counts.

    `asked`: the call-site ids this run asked about, when the run was scoped (`--focus join`). An earlier candidate
    outside them was not asked about, so nothing this run said applies to it: it is kept as it was (`unasked` counts
    them), and `inventory` must be the whole inventory, not the scoped one, for its call site to be found."""
    out = {"candidates": 0, "variants": 0, "unasked": 0, "from": (earlier or {}).get("generated_at", "")}
    if not earlier or earlier.get("engine") != engine:
        return out
    sites = {c["id"]: c for c in inventory.get("call_sites") or [] if c.get("id")}
    mine = {c["id"]: c for c in candidates}
    said = {r["id"]: r for r in rejected if r.get("id")}
    have = {canonical_table(d["name"], engine) for d in definitions}
    old_defs = {canonical_table(d["name"], engine): d for d in earlier.get("table_definitions") or []}

    def shape(v: dict) -> tuple:
        return (v.get("kind"), " ".join((v.get("sql") or "").split()), tuple(" ".join(s.split()) for s in v.get("setup_sql") or []))

    for old in earlier.get("candidates") or []:
        site = sites.get(old.get("id"))
        if not site or site.get("sql_hash") != (old.get("site") or {}).get("sql_hash"):
            continue                    # the query changed or is gone: what was said about it no longer applies
        now = mine.get(old["id"])
        if now is None and asked is not None and old["id"] not in asked:
            candidates.append(dict(old))
            mine[old["id"]] = candidates[-1]
            out["unasked"] += 1
            for t in old.get("tables") or []:
                if canonical_table(t, engine) not in have and canonical_table(t, engine) in old_defs:
                    definitions.append(old_defs[canonical_table(t, engine)])
                    have.add(canonical_table(t, engine))
        elif now is None:
            verdict = said.pop(old["id"], None)
            reason = (f"the latest run rejected this query as {verdict.get('code') or 'other'}: {(verdict.get('detail') or verdict.get('reason') or '')[:200]}"
                      if verdict else "the latest run did not return this query as a candidate")
            kept = {**old, "carried_from": (old.get("carried_from") or {"generated_at": earlier.get("generated_at", "")}) | {"reason": reason}}
            candidates.append(kept)
            mine[old["id"]] = kept
            out["candidates"] += 1
            for t in old.get("tables") or []:
                if canonical_table(t, engine) not in have and canonical_table(t, engine) in old_defs:
                    definitions.append(old_defs[canonical_table(t, engine)])
                    have.add(canonical_table(t, engine))
        else:
            seen = {shape(v) for v in now.get("variants") or []}
            for v in old.get("variants") or []:
                if shape(v) not in seen:
                    seen.add(shape(v))
                    now.setdefault("variants", []).append({**v, "from_earlier_run": v.get("from_earlier_run") or earlier.get("generated_at", "")})
                    out["variants"] += 1
    rejected[:] = [r for r in rejected if r.get("id") in said or not r.get("id")]
    return out


SQL_START = re.compile(r"\s*(?:--[^\n]*\n\s*)*(?:select|with|\(|values|table|explain)\b", re.I)
SCHEMA_KINDS = ("index", "skip_index", "projection", "ordering_key", "partitioning")


def _variants_runnable(cand: dict) -> list[dict]:
    """The variants, with the `sql` of a schema change that is a placeholder (`SAME_AS_BASELINE`, "unchanged", empty)
    put back to the baseline it stands for: the prompt asks for the unchanged baseline there, and a token in its place
    failed on the server as a syntax error (`sql_from_baseline` says it was put back)."""
    out = []
    for v in cand.get("variants") or []:
        if v.get("kind") in SCHEMA_KINDS and not SQL_START.match(v.get("sql") or "") and cand.get("baseline_sql"):
            v = {**v, "sql": cand["baseline_sql"], "sql_from_baseline": True}
        out.append(v)
    return out


def _candidate(cand: dict, site: dict, label: str, engine: str = "clickhouse") -> dict:
    return {
        "finding": label,
        **cand,
        "variants": _variants_runnable(cand),
        "tables": list(dict.fromkeys(canonical_table(t, engine) for t in cand.get("tables") or [])),
        "params": {p["name"]: p["value"] for p in cand.get("params", [])},
        "origin": {**(cand.get("origin") or {"role": site_role(site), "kind": "unknown", "entry_points": [], "path": [],
                                              "frequency": {"trigger": "unknown", "every_seconds": 0, "in_loop": False, "cache_seconds": 0, "note": ""}}),
                   "verified": bool(cand.get("origin"))},
        "site": {**{k: site[k] for k in ("file", "line", "symbol", "sink", "resolution", "flags", "sql_hash", "same_sql_sites", "score")},
                 "role": site_role(site), "origins": site.get("origins") or [], "origin_count": site.get("origin_count", 0)},
        "original_sql": site["sql"],
    }


def _label_number(label: str) -> int:
    m = re.fullmatch(r"Q-(\d+)", label or "")
    return int(m.group(1)) if m else 0


def run_plan(inventory: dict, root: Path, runner: AgentRunner, plan: Plan, *, engine_version: str, top: int = 10,
             model: str | None = None, max_budget_usd: float | None = None, out_dir: Path | None = None,
             resume: bool = False, concurrency: int = CONCURRENCY, on_event=lambda name, label, counts: None,
             facts=None, prompt_version: str | None = None, other_costs: dict | None = None, keep_earlier: bool = True,
             full_inventory: dict | None = None, fresh=False, store=None, tell=None, notes=None) -> dict:
    """Run the plan's batches, a few at a time, and merge what the agent returned.

    With `facts` (a pulled database catalog) every batch is given the real definition of each table it reads,
    so no batch assembles its own; the agent returns definitions only for tables the catalog does not have.

    Every answer is stored per statement as it lands (verdicts.py, `<out_dir>/agent_verdicts.json`): a query answered
    before, with the same SQL, the same table definitions, engine, version and prompt, is not asked again (`plan.cached`);
    `fresh` asks again (True: every query; a set: the findings, ids or paths it names). Older per-batch answers
    (`rank_batches/batch-*.json`) are migrated once and kept. `resume` is accepted and changes nothing: reuse is the default.
    `max_budget_usd` is a total: a batch is given a share of what is left and is not started when the share is too
    small to finish. A batch that runs out of time is asked again in two halves, once.
    A candidate's finding label is given when its batch finishes and is kept in `rank_batches/labels.json` by
    call-site id, so a query keeps its label across re-runs. Raises AgentError when no batch finished and none could
    start for a reason other than the budget (a run that the budget stopped returns what it has).

    `engine_version` is recorded and is part of a verdict's key (`prompt_version` is the text the prompt shows for it).
    Every agent call that was paid for is added to `rank_batches/ledger.json`, `other_costs` (the area classification)
    included, so the result's `agent.cost_total_usd` is what this out dir has cost over all invocations; the ledger is
    never reset. `keep_earlier`: candidates and variants of the rank.json already in the out dir are kept when this run
    does not return them (merge_earlier); with it off, the labels start again.

    A focused plan (`plan.focus`, `codecop rank --focus join`) asks about a part of the queries: it adds to the ranking
    already in the out dir and updates the candidates it asked about; every other candidate, rejection, shortlist entry
    and batch record is kept as it was (merge_focused). `full_inventory`: the inventory before it was scoped to the
    focus, where the kept candidates' call sites are looked up. `tell(step, items, estimate)`: said before each agent
    call, so the run's ledger (budget.Run) knows what the call asks about."""
    engine = plan.engine
    store_dir = (out_dir / "rank_batches") if out_dir else None
    start_over = not keep_earlier and not plan.focus
    earlier = _read_json(out_dir / "rank.json", None) if out_dir and not start_over else None
    earlier = earlier if isinstance(earlier, dict) and earlier.get("engine") == engine else None
    verdict_store = prepare_cache(plan, inventory, out_dir, engine_version=engine_version, facts=facts,
                                  fresh=True if (start_over and fresh is False) else fresh, store=store, full_inventory=full_inventory)
    asked_ids = ({c["id"] for c in plan.items} | {c["id"] for c, _ in plan.cached}) if plan.focus else None
    on_disk: list[dict] = []
    if store_dir and store_dir.is_dir():
        for path in sorted(store_dir.glob("batch-*.json")):
            data = _read_json(path, None)
            if isinstance(data, dict):
                on_disk.append(data)
    ledger = load_ledger(store_dir, on_disk)
    if start_over and store_dir:
        (store_dir / "labels.json").unlink(missing_ok=True)
    invocation = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "engine_version": engine_version, "resume": resume,
                  "calls": [{"kind": k, "cost_usd": round(float(v or 0), 6)} for k, v in (other_costs or {}).items() if v]}
    ledger["invocations"].append(invocation)
    # call-site id -> label. The rank.json in the out dir is what the user last saw; then the registry; then the stored batches.
    registry: dict[str, str] = {}
    if not start_over:
        for d in sorted(on_disk, key=lambda d: d.get("finished_at", "")):
            for site_id, lb in (d.get("labels") or {}).items():
                registry.setdefault(site_id, lb)
        registry.update({k: v for k, v in (_read_json(store_dir / "labels.json", {}) if store_dir else {}).items() if isinstance(v, str)})
        registry.update({c["id"]: c["finding"] for c in (earlier or {}).get("candidates") or [] if c.get("id") and c.get("finding")})
    lock = threading.Condition()        # also wakes batches that wait for budget held by running ones
    state = {"spent": 0.0, "reserved": 0.0, "running": 0, "costliest": 0.0,
             "label": max((_label_number(lb) for lb in registry.values()), default=0)}

    def save_memory() -> None:
        if store_dir:
            store_dir.mkdir(parents=True, exist_ok=True)
            (store_dir / "ledger.json").write_text(json.dumps(ledger, indent=1))
            (store_dir / "labels.json").write_text(json.dumps(registry, indent=1, sort_keys=True))

    def label_of(site_id: str) -> str:
        """Under the lock: the finding label of a query, a new one the first time it is a candidate."""
        if site_id not in registry:
            state["label"] += 1
            registry[site_id] = f"Q-{state['label']:03d}"
        return registry[site_id]

    total = len(plan.batches)
    defs_by_batch: list[list[dict]] = [[] for _ in plan.batches]     # table definitions, as each batch returned them
    records: list[dict | None] = [None] * total
    outputs: list[dict | None] = [None] * total
    started = time.monotonic()

    # the queries answered before: one record that cost nothing, their stored answers as its output
    cached_ids = {c["id"] for c, _ in plan.cached}
    cached_output = {"candidates": [], "rejected": [], "table_definitions": []}
    with lock:
        for c, v in plan.cached:
            if v.get("answer") == "candidate":
                cand = {**v["candidate"], "id": c["id"]}
                cached_output["candidates"].append(cand)
                label_of(c["id"])
                cached_output["table_definitions"] += list(v.get("definitions") or [])
            else:
                cached_output["rejected"].append({**(v.get("rejection") or {}), "id": c["id"]})
    cached_defs = merge_definitions(cached_output["table_definitions"], engine) if cached_output["table_definitions"] else []

    def finish(index: int, items: list[dict], data: dict, reused: bool) -> None:
        """Under the lock: keep the batch's output and merge its table definitions (the first definition of a name wins)."""
        output = data["output"]
        defs_by_batch[index] = list(output.get("table_definitions") or [])
        outputs[index] = data
        a = data.get("agent") or {}
        ids = {c["id"] for c in items}
        records[index] = {"index": index, "key": data["key"], "queries": len(items), "status": "done", "reason": "", "reused": reused,
                          "cost_usd": a.get("cost_usd", 0.0), "turns": a.get("turns", 0), "duration_s": a.get("duration_s", 0.0),
                          "candidates": sum(1 for c in output.get("candidates") or [] if c.get("id") in ids),
                          "rejected": sum(1 for r in output.get("rejected") or [] if r.get("id") in ids),
                          **({"split": True} if data.get("split") else {})}

    def progress(index: int) -> dict:
        done = [r for r in records if r]
        return {"batch": index + 1, "batches": total, "done": sum(1 for r in done if r["status"] == "done"),
                "failed": sum(1 for r in done if r["status"] != "done"),
                "candidates_total": sum(r.get("candidates", 0) for r in done),
                "cost_total_usd": round(sum(r.get("cost_usd", 0.0) for r in done), 4),
                "answered_before": len(plan.cached)}

    def real_for(names: set[str]) -> list[dict]:
        """The real definitions of the tables named, each with a line of real size facts for the prompt."""
        if not facts:
            return []
        return [{**d, "note": facts.table_note(engine, d["name"])} for d in facts.definitions(engine, {canonical_table(n, engine) for n in names})]

    flavor = "real catalog" if facts and facts.tables(engine) else ""
    schema = engines.get(engine).rank_schema(load_schema("rank_output"))

    def ask(items: list[dict], cap, known: list[dict], index: int):
        """One agent call about `items`: (result, error)."""
        prompt = build_prompt(inventory, items, plan.select_sites, engine, prompt_version or engine_version, top, known, (index + 1, total),
                              plan.max_sql_chars, focus=plan.focus,
                              notes=notes({t.split(".")[-1] for c in items for t in c["tables"]}, {c.get("file") for c in items}) if notes else "")
        if tell:
            lo, hi = plan.per_query_usd
            tell("assemble" if plan.focus == "assembled" else "rank", len(items), (round(lo * len(items), 2), round(hi * len(items), 2)))
        try:
            return runner.run(prompt, schema, root, model=model, max_budget_usd=cap), ""
        except AgentError as e:
            return None, str(e)
        except Exception as e:      # anything else from a runner is a failed batch too, not a hung pool
            return None, f"{type(e).__name__}: {e}"

    def store_verdicts(items: list[dict], output: dict, known: list[dict], cost: float, key: str) -> None:
        ids = {c["id"] for c in items}
        cands = {c.get("id"): c for c in output.get("candidates") or [] if c.get("id") in ids}
        rejs = {r.get("id"): r for r in output.get("rejected") or [] if r.get("id") in ids and r.get("id") not in cands}
        defs = list(output.get("table_definitions") or []) + [d for d in known if d.get("source") != "real catalog"]
        share = round(cost / max(len(items), 1), 6)
        for c in items:
            k = plan.keys.get(c["id"])
            if not k:
                continue
            base = {"kind": "rank" + (f":{plan.focus}" if plan.focus else ""), "id": c["id"], "sql_hash": c.get("sql_hash", ""),
                    "tables": c.get("tables") or [], "engine": engine, "engine_version": engine_version, "batch_key": key,
                    "cost_share_usd": share, "file": c.get("file", ""), "line": c.get("line", 0)}
            if c["id"] in cands:
                verdict_store.put(k, {**base, "answer": "candidate", "candidate": cands[c["id"]],
                                      "definitions": _defs_for(cands[c["id"]], defs, engine)}, save=False)
            elif c["id"] in rejs:
                verdict_store.put(k, {**base, "answer": "rejected", "rejection": rejs[c["id"]]}, save=False)
            # a query the agent said nothing about is not stored: it is asked again next time
        verdict_store.save()

    def work(index: int, items: list[dict]) -> None:
        asked = flavor + ("+workload" if any(c.get("measured") for c in items) else "")
        cut = cut_flavor(items, plan.max_sql_chars)
        asked = f"{asked}+{cut}" if cut else asked
        asked = f"{asked}+focus={plan.focus}" if plan.focus else asked      # a focused question is not the plain one
        key = batch_key(items, engine, engine_version, top, asked)
        with lock:
            cap = None
            while max_budget_usd:
                # An even share of what is left for each free slot, but never less than a batch is known to need:
                # a call that runs into its limit costs the limit and returns nothing.
                left = max_budget_usd - state["spent"] - state["reserved"]
                need = max(state["costliest"], len(items) * plan.per_query_usd[1])
                cap = min(left, max(left / max(concurrency - state["running"], 1), need, MIN_BATCH_BUDGET_USD))
                if cap >= max(MIN_BATCH_BUDGET_USD, 0.75 * state["costliest"]):
                    break
                if state["running"]:        # running batches hold more than they will spend: wait for one to finish
                    lock.wait()
                    continue
                records[index] = {"index": index, "key": key, "queries": len(items), "status": "skipped", "reason": "budget",
                                  "reused": False, "cost_usd": 0.0, "turns": 0, "duration_s": 0.0, "candidates": 0, "rejected": 0}
                on_event("batch_skipped", f"Batch {index + 1} of {total}: budget reached", {**progress(index), "queries": len(items)})
                return
            if cap is not None:
                state["reserved"] += cap
            state["running"] += 1
            real = real_for({t for c in items for t in c["tables"]})
            real_names = {d["name"] for d in real}
            # What a batch is told must not depend on which batches happened to finish before it started: the first
            # batch's definitions (it runs alone) and the stored answers' definitions, nothing that ran beside it.
            settled = [d for i, batch in enumerate(defs_by_batch) if i == 0 for d in batch] + cached_defs
            known = real + [d for d in merge_definitions(settled, engine) if d["name"] not in real_names]
        on_event("batch_started", f"Batch {index + 1} of {total}: {len(items)} queries",
                 {"batch": index + 1, "batches": total, "queries": len(items), "known_tables": len(known)})
        result, error = ask(items, cap, known, index)
        split = False
        if result is None and "did not finish within" in error and len(items) > 1:
            # out of time: asked again in two halves, once, so the batch is not lost
            half = len(items) // 2
            parts = [ask(part, (cap / 2) if cap else None, known, index) for part in (items[:half], items[half:])]
            if all(r is not None for r, _ in parts):
                split = True
                from .agent import AgentResult
                outs = [r.output for r, _ in parts]
                result = AgentResult(output={"candidates": [c for o in outs for c in o.get("candidates") or []],
                                             "rejected": [x for o in outs for x in o.get("rejected") or []],
                                             "table_definitions": [d for o in outs for d in o.get("table_definitions") or []]},
                                     model=parts[0][0].model, cost_usd=sum(float(r.cost_usd or 0) for r, _ in parts),
                                     duration_s=sum(float(r.duration_s or 0) for r, _ in parts), turns=sum(int(r.turns or 0) for r, _ in parts),
                                     usage={k: sum(int((r.usage or {}).get(k) or 0) for r, _ in parts) for k in (parts[0][0].usage or {})})
            else:
                error = next((e for r, e in parts if r is None), error)
        with lock:
            state["running"] -= 1
            state["reserved"] -= cap or 0.0
            lock.notify_all()
            if result is None:
                over = "budget" in error.lower()
                # a failed call does not say what it spent: count its whole share, so the total stays under the limit
                state["spent"] += (cap or 0.0) if over else 0.0
                invocation["calls"].append({"kind": "batch", "key": key, "status": "failed", "cost_usd": 0.0,
                                            "note": "a failed call does not report what it spent"})
                save_memory()
                records[index] = {"index": index, "key": key, "queries": len(items), "status": "failed" if not over else "skipped",
                                  "reason": "budget" if over else "agent_error", "error": error[:300], "reused": False,
                                  "cost_usd": 0.0, "turns": 0, "duration_s": 0.0, "candidates": 0, "rejected": 0}
                on_event("batch_failed", f"Batch {index + 1} of {total}: " + ("budget reached" if over else "failed"),
                         {**progress(index), "queries": len(items), "reason": records[index]["reason"]})
                return
            state["spent"] += result.cost_usd
            state["costliest"] = max(state["costliest"], result.cost_usd)
            ids = {c["id"] for c in items}
            labels = {}
            for cand in result.output.get("candidates") or []:
                if cand.get("id") in ids and cand["id"] not in labels:
                    labels[cand["id"]] = label_of(cand["id"])      # a query that was labelled before keeps its label
            invocation["calls"].append({"kind": "batch", "key": key, "status": "done", "cost_usd": round(result.cost_usd, 6)})
            save_memory()
            data = {"schema_version": 1, "key": key, "status": "done", "ids": sorted(ids), "labels": labels,
                    "question": {"engine": engine, "top": top, "flavor": asked}, "engine_version": engine_version,
                    "sql_hashes": {c["id"]: c.get("sql_hash", "") for c in items},     # which SQL each answer is about
                    "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "agent": {"runner": runner.name, "model": result.model, "cost_usd": result.cost_usd,
                              "duration_s": result.duration_s, "turns": result.turns, "usage": result.usage},
                    "output": result.output, "verdicts": True, **({"split": True} if split else {})}
            if store_dir:
                store_dir.mkdir(parents=True, exist_ok=True)
                (store_dir / f"batch-{key}.json").write_text(json.dumps(data, indent=1, ensure_ascii=False))
            store_verdicts(items, result.output, known, float(result.cost_usd or 0), key)
            finish(index, items, data, False)
            rec = records[index]
            on_event("batch_finished", f"Batch {index + 1} of {total}: {rec['candidates']} candidates",
                     {**progress(index), "queries": len(items), "candidates": rec["candidates"], "rejected": rec["rejected"],
                      "cost_usd": round(result.cost_usd, 4), "turns": result.turns, "duration_s": round(result.duration_s, 1),
                      "reused": False})

    if plan.cached:
        on_event("batch_finished", f"{len(plan.cached)} queries answered before: not asked again",
                 {"batch": 0, "batches": total, "done": 0, "failed": 0, "queries": len(plan.cached),
                  "candidates": len(cached_output["candidates"]), "rejected": len(cached_output["rejected"]),
                  "cost_usd": 0.0, "reused": True, "answered_before": len(plan.cached), "candidates_total": len(cached_output["candidates"]),
                  "cost_total_usd": 0.0})
    if total:
        # The first batch (the most valuable) runs alone: the batches that then run side by side all start from its
        # table definitions instead of each assembling their own.
        work(0, plan.batches[0])
        with ThreadPoolExecutor(max_workers=max(concurrency, 1), thread_name_prefix="codecop-rank") as pool:
            for future in [pool.submit(work, i, items) for i, items in enumerate(plan.batches) if i and records[i] is None]:
                future.result()
        if not any(r and r["status"] == "done" for r in records) and not plan.cached:
            first = next((r for r in records if r and r.get("error") and r.get("reason") != "budget"), None)
            if first or all(r and r.get("reason") != "budget" for r in records):
                raise AgentError(first["error"] if first else "The budget is too small to run one batch.")

    every = plan.items + [c for c, _ in plan.cached]
    by_id = {c["id"]: c for c in plan.unasked + every}
    candidates, rejected, usage = [], [], Counter()
    models = []
    sources_out = [(plan.batches[i], data) for i, data in enumerate(outputs) if data is not None]
    if plan.cached:
        sources_out.append(([c for c, _ in plan.cached], {"output": cached_output, "labels": {}}))
    for batch, data in sources_out:
        ids = {c["id"] for c in batch}
        for cand in data["output"].get("candidates") or []:
            label = registry.get(cand.get("id")) or (data.get("labels") or {}).get(cand.get("id"))
            if cand.get("id") in ids and label:      # an id that was not in the batch is the agent's mistake: dropped
                candidates.append(_candidate(cand, by_id[cand["id"]], label, engine))
        returned = {c["id"] for c in candidates}
        rejected += [r for r in data["output"].get("rejected") or [] if r.get("id") in ids and r["id"] not in returned]
        a = data.get("agent") or {}
        usage.update({k: v for k, v in (a.get("usage") or {}).items() if isinstance(v, (int, float))})
        if a.get("model"):
            models.append(a["model"])
    seen: set[str] = set()
    candidates = [c for c in sorted(candidates, key=lambda c: _label_number(c["finding"])) if not (c["id"] in seen or seen.add(c["id"]))]
    for c in candidates:
        if c["id"] in cached_ids:
            c["answered_before"] = True         # a stored verdict, not asked again (verdicts.py)
    fresh_records = [r for r in records if r and not r["reused"]]
    # A table the catalog has is built from its real definition, whatever a batch returned for it. Only the tables
    # a candidate reads are kept from the catalog: the sandbox loads every definition listed.
    if facts:           # `prod.events` in a candidate is the catalog's `events`: one name for the definition, the profile and the sandbox
        for c in candidates:
            c["tables"] = list(dict.fromkeys((facts.definition(engine, t) or {"name": t})["name"] for t in c["tables"]))
    real = [{k: v for k, v in d.items() if k != "note"} for d in real_for({t for c in candidates for t in c["tables"]})]
    real_names = {d["name"] for d in real}
    final_definitions = real + [d for d in merge_definitions([d for batch in defs_by_batch for d in batch] + cached_defs, engine)
                                if d["name"] not in real_names]
    # What earlier runs found: the rank.json this result replaces, then every stored batch this result is not made of.
    carried = {"candidates": 0, "variants": 0, "from": (earlier or {}).get("generated_at", "")}
    sources = [earlier] if earlier else []
    used = {data.get("key") for data in outputs if data}
    for d in sorted(on_disk, key=lambda d: d.get("finished_at", "")):
        if d.get("status") != "done" or d.get("key") in used:
            continue
        old = [_candidate(c, by_id[c["id"]], registry.get(c["id"]) or (d.get("labels") or {}).get(c["id"], ""), engine)
               for c in (d.get("output") or {}).get("candidates") or []
               if c.get("id") in by_id and (d.get("sql_hashes") or {}).get(c["id"], by_id[c["id"]].get("sql_hash")) == by_id[c["id"]].get("sql_hash")]
        sources.append({"engine": engine, "generated_at": d.get("finished_at", ""), "candidates": [c for c in old if c["finding"]],
                        "table_definitions": (d.get("output") or {}).get("table_definitions") or []})
    if asked_ids is not None:
        carried["unasked"] = 0
    for source in sources if (keep_earlier or plan.focus) else []:
        got = merge_earlier(candidates, rejected, final_definitions, source, full_inventory or inventory, engine, asked_ids)
        carried["candidates"] += got["candidates"]
        carried["variants"] += got["variants"]
        if asked_ids is not None:
            carried["unasked"] += got["unasked"]
        carried["from"] = carried["from"] or got["from"]
    candidates.sort(key=lambda c: _label_number(c["finding"]))
    if plan.focus == "assembled":
        # the statements this pass wrote out from their builders: where their SQL comes from (assemble.label)
        from .assemble import label as assembled_label
        for c in candidates:
            if c["id"] in (asked_ids or set()) and c["id"] in by_id:
                c.update(assembled_label(c, by_id[c["id"]]))
        # what this pass did not write out and gave no known code for ("too large to assemble", "not assembled in this
        # pass") is still SQL built at run time: never "nothing to gain" on prose
        for r in rejected:
            if r.get("id") in (asked_ids or set()) and (r.get("code") or "other") not in REJECTION_CODES:
                r.update(code="unresolved_sql", agent_code=r.get("code") or "other")
    # the queries rejected by rule before the agent (skip_rules): listed with the agent's rejections, `by_rule` and the
    # measured numbers saying who decided. A query an earlier run made a candidate stays one (merge_earlier).
    have_ids = {c["id"] for c in candidates} | {r.get("id") for r in rejected}
    rejected += [r for r in plan.skipped if r["id"] not in have_ids]
    # every column a candidate reads is in its table's definition, from the repository's schema when no batch kept it,
    # or the candidate says why it is not (definitions.py); and the definitions carry the schema's indexes
    from .definitions import complete
    done, completed = complete({"engine": engine, "candidates": candidates, "table_definitions": final_definitions}, inventory)
    candidates, final_definitions = done["candidates"], done["table_definitions"]
    save_memory()
    batch_records = [r for r in records if r]
    shortlist = [{**{k: c[k] for k in ("id", "file", "line", "score", "flags")}, "batch": i,
                  **({"measured_read_bytes": c["measured"]["read_bytes"], "measured_executions": c["measured"]["executions"],
                      **({"located": True} if c["measured"].get("located") else {})}
                     if c.get("measured") else {})}
                 for i, batch in enumerate(plan.batches) for c in batch]
    extra_index = total
    if plan.cached:
        batch_records.append({"index": extra_index, "key": "stored-verdicts", "queries": len(plan.cached), "status": "done", "reason": "",
                              "reused": True, "answered_before": True, "cost_usd": 0.0, "turns": 0, "duration_s": 0.0,
                              "candidates": len(cached_output["candidates"]), "rejected": len(cached_output["rejected"])})
        shortlist += [{**{k: c[k] for k in ("id", "file", "line", "score", "flags")}, "batch": extra_index, "answered_before": True}
                      for c, _ in plan.cached]
        extra_index += 1
    if plan.unasked:
        # left out to stay within the run budget: not asked yet, with the step that would judge them (budget.py)
        batch_records.append({"index": extra_index, "key": "not-asked", "queries": len(plan.unasked), "status": "skipped", "reason": "budget",
                              "reused": False, "cost_usd": 0.0, "turns": 0, "duration_s": 0.0, "candidates": 0, "rejected": 0,
                              "next_step": "ask_agent_to_rank"})
        shortlist += [{**{k: c[k] for k in ("id", "file", "line", "score", "flags")}, "batch": extra_index, "not_asked": True}
                      for c in plan.unasked]
    result = {
        "schema_version": 1,
        "tool_version": __version__,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "commit": (inventory.get("repo") or {}).get("commit", ""),
        "engine": engine,
        "engine_version": engine_version,
        # candidates and variants kept from the rank.json this one replaces (merge_earlier): {candidates, variants, from}
        "carried": carried,
        "agent": {
            "runner": runner.name,
            **billing(runner),
            "model": Counter(models).most_common(1)[0][0] if models else "",
            # every batch that makes up this result (queries answered before cost nothing here: they were paid once)
            "cost_usd": round(sum(r["cost_usd"] for r in records if r), 4),
            "cost_this_invocation_usd": round(sum(float(c.get("cost_usd") or 0) for c in invocation["calls"]), 4),
            # everything the agent was paid for in this out dir: every invocation, batches that were run again or
            # replaced and the area classification included (rank_batches/ledger.json)
            "cost_total_usd": ledger_total(ledger),
            "invocations": sum(1 for i in ledger["invocations"] if i.get("calls")) or 1,
            "duration_s": round(time.monotonic() - started, 1) if fresh_records else 0.0,     # wall clock of this invocation
            "turns": sum(r["turns"] for r in records if r),
            "usage": dict(usage),
            "answered_before": len(plan.cached),
            "not_asked": len(plan.unasked),
        },
        "depth": plan.depth,
        # the prompt showed each query's SQL up to this length; `sql_cut` lists the queries it cut (sql_too_long_for_agent)
        "max_sql_chars": plan.max_sql_chars,
        "sql_cut": [{"id": c["id"], "chars": len((c.get("sql") or "").strip())} for c in plan.cut_items()],
        "select_sites": plan.select_sites,
        "unique_queries": plan.unique_queries,
        "paths": plan.paths,              # the --path filter, so coverage can recount the same sites later
        "batches": batch_records,
        "shortlist": shortlist,
        "candidates": candidates,
        "table_definitions": final_definitions,
        "scoring": "measured load" if any(c.get("measured") for c in every) else "static heuristics",
        "located_pieces": sum(1 for c in every if (c.get("measured") or {}).get("located")),
        "rejected": rejected,
        # skipped by rule before the agent (skip_rules): counts and the estimate of what they would have cost
        "skipped_by_rule": plan.skip_estimate(),
        # what the per-statement verdicts did for this run (verdicts.py)
        "verdicts": {"answered_before": len(plan.cached), "asked": sum(len(b) for b in plan.batches), "not_asked": len(plan.unasked),
                     "stored": verdict_store.count()},
        **({"definitions_completed": completed} if completed else {}),
    }
    if plan.pool is not None:           # the plan as it was planned: a later run_plan of it takes the stored answers out again
        plan.batches, plan.unasked = plan.pool
        plan.cached, plan.cache_ready, plan.pool = [], False, None
    return merge_focused(result, earlier, asked_ids, plan.focus) if plan.focus else result


def merge_focused(result: dict, earlier: dict | None, asked: set[str] | None, focus: str) -> dict:
    """A focused run's result laid over the ranking it adds to. The candidates are merged already (merge_earlier with
    `asked`); here the rest: the earlier rejections, shortlist entries and batch records of the queries this run did not
    ask about are kept, this run's batches are numbered after the earlier ones (a shortlist entry names its batch), and
    the ranking keeps the earlier scope (depth, paths, SELECT call sites). `focus_runs` lists the focused runs."""
    if not earlier:
        return {**result, "focus_runs": [{"focus": focus, "generated_at": result["generated_at"], "queries": len(result["shortlist"]),
                                          "candidates": len(result["candidates"])}]}
    asked = asked or set()
    old_batches = list(earlier.get("batches") or [])
    offset = max((int(b.get("index", -1)) for b in old_batches), default=-1) + 1
    batches = old_batches + [{**b, "index": int(b["index"]) + offset, "focus": focus} for b in result["batches"]]
    shortlist = [s for s in earlier.get("shortlist") or [] if s.get("id") not in asked] + [
        {**s, "batch": int(s["batch"]) + offset, "focus": focus} for s in result["shortlist"]]
    here = {r.get("id") for r in result["rejected"]} | {c["id"] for c in result["candidates"]}
    rejected = [r for r in earlier.get("rejected") or [] if r.get("id") not in asked and r.get("id") not in here] + result["rejected"]
    out = {**result, "batches": batches, "shortlist": shortlist, "rejected": rejected}
    for key in ("depth", "paths", "select_sites", "unique_queries", "max_sql_chars", "scoring"):
        if key in earlier:
            out[key] = earlier[key]
    out["located_pieces"] = int(earlier.get("located_pieces") or 0) + int(result.get("located_pieces") or 0)
    out["sql_cut"] = [x for x in earlier.get("sql_cut") or [] if x.get("id") not in asked] + list(result.get("sql_cut") or [])
    out["focus_runs"] = list(earlier.get("focus_runs") or []) + [{"focus": focus, "generated_at": result["generated_at"],
                                                                  "queries": len(result["shortlist"]),
                                                                  "candidates": sum(1 for c in result["candidates"] if c["id"] in asked)}]
    return out


def rank(inventory: dict, root: Path, runner: AgentRunner, *, engine: str, engine_version: str, top: int = 10,
         shortlist_size: int = BATCH_SIZE, paths: list[str] | None = None, model: str | None = None,
         max_budget_usd: float | None = None, depth: str = "top", **options) -> dict:
    """Plan and run in one call. `options` are passed to run_plan (out_dir, resume, concurrency, on_event)."""
    return run_plan(inventory, root, runner, plan(inventory, engine, depth=depth, shortlist_size=shortlist_size, paths=paths),
                    engine_version=engine_version, top=top, model=model, max_budget_usd=max_budget_usd, **options)


# ---- areas: the agent says what each part of the repo is ----------------

def group_areas(inventory: dict) -> list[dict]:
    """Directory groups with call sites. discover writes `areas`; older inventories get top-level directories."""
    if inventory.get("areas"):
        return inventory["areas"]
    groups: dict[str, dict] = {}
    for c in inventory["call_sites"]:
        parts = c["file"].split("/")
        path = "/".join(parts[:2]) if len(parts) > 2 else (parts[0] if len(parts) > 1 else ".")
        g = groups.setdefault(path, {"path": path, "role": "", "description": "", "basis": "path", "sites": 0, "sample_files": []})
        g["sites"] += 1
        if len(g["sample_files"]) < 5 and c["file"] not in g["sample_files"]:
            g["sample_files"].append(c["file"])
        g.setdefault("_roles", Counter())[site_role(c)] += 1
    for g in groups.values():
        g["role"] = g.pop("_roles").most_common(1)[0][0]
    return sorted(groups.values(), key=lambda g: -g["sites"])


AREAS_FILE = "agent_areas.json"       # in the out dir: the agent's verdict per code area, so an unchanged area is not asked again


def classify_areas(inventory: dict, root: Path, runner: AgentRunner | None, *, model: str | None = None,
                   max_budget_usd: float | None = None, limit: int = 80, out_dir: Path | None = None, fresh: bool = False) -> dict:
    """One agent call that corrects the path-based role of each code area, then applies it to the call sites.

    Area guesses never override a trace. A separate per-file decision can promote traced CLI commands. With `out_dir`
    the verdicts are stored per area (agent_areas.json) and only areas not answered before are asked about; when every
    area was answered before no agent is started (`runner` may then be None) and the cost is 0."""
    areas = group_areas(inventory)[:limit]
    stored = {} if fresh or not out_dir else {k: v for k, v in (_read_json(out_dir / AREAS_FILE, {}) or {}).get("areas", {}).items()
                                              if isinstance(v, dict)}
    from . import access_review, db_topology, file_roles
    review = access_review.pending(inventory, fresh)
    files = file_roles.pending(inventory, fresh)
    connections = db_topology.pending(inventory, fresh)
    todo = [a for a in areas if a["path"] not in stored]
    cost = duration = 0.0
    model_used = ""
    verdicts = {p: v for p, v in stored.items()}
    if todo or files or connections or review:
        if runner is None:
            raise AgentError("no agent to classify the code areas")
        listing = "\n".join(
            f"- {a['path']}  (path guess: {a['role'] or 'unknown'}; {a['sites']} call sites; e.g. {', '.join(a.get('sample_files', [])[:3])})"
            for a in todo)
        if files:
            listing += "\n\n## Individual files (one answer per exact file path in the same areas array)\n"
            for p, v in files.items():
                if v.get("commands"):
                    listing += f"- {p} (traced command entry points: {', '.join(v['commands'])})\n"
                else:
                    listing += f"- {p} (test importers: {', '.join(v['test_imports']) or 'none seen'}; test syntax: {v['marker']})\n"
        listing += access_review.prompt(inventory, out_dir) if review else "\nReturn [] for database_calls."
        listing += db_topology.prompt(inventory, connections)

        result = runner.run(_fill(load_prompt("areas"), {"areas": listing}), load_schema("areas_output"), root,
                            model=model, max_budget_usd=max_budget_usd)
        answers = {a["path"]: a for a in result.output.get("areas", [])}
        if files:
            file_roles.save(root, files, answers)
        if review and "database_calls" in result.output:
            access_review.apply(root, inventory, result.output["database_calls"])
            from . import library_sql
            library_sql.attach(root, inventory)
        if connections:
            db_topology.save(root, connections, result.output.get("connections") or [])
        got = {a["path"]: answers[a["path"]] for a in todo if a["path"] in answers}
        verdicts.update(got)
        cost, duration, model_used = float(result.cost_usd or 0), float(result.duration_s or 0), result.model
        if out_dir:
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / AREAS_FILE).write_text(json.dumps({"schema_version": 1, "areas": {**stored, **{p: {k: v.get(k) for k in (
                    "path", "role", "description", "confidence")} for p, v in got.items()}}}, indent=1, ensure_ascii=False))
            except OSError:
                pass
    for a in areas:
        v = verdicts.get(a["path"])
        if v:
            a.update(role=v.get("role") or a.get("role") or "unknown", description=v.get("description") or "", basis="agent",
                     confidence=v.get("confidence") or "medium")
    inventory["areas"] = areas
    by_len = sorted((a for a in areas if a["basis"] == "agent" and a["role"] != "unknown"), key=lambda a: -len(a["path"]))
    changed = 0
    for c in inventory["call_sites"]:
        if c.get("role_basis") == "entry_point" and c.get("role") not in (None, "", "unknown"):
            continue
        area = next((a for a in by_len if a["path"] == "." or c["file"] == a["path"] or c["file"].startswith(a["path"].rstrip("/") + "/")), None)
        if area is None or (area["role"] == "test" and not c.get("is_test")):
            continue  # a directory verdict alone must never hide an application query
        # tests inside an app directory stay tests: the agent classifies the area, not each file
        role = "test" if c.get("is_test") and area["role"] != "test" else area["role"]
        if role != "test" and RUNS_ONCE_PATH.search(c["file"]):
            role = "migration"      # a migration, seed or backfill inside an app area still runs once
            if c.get("role") != role:
                changed += 1
            c["role"], c["role_basis"] = role, "path"
            continue
        if c.get("role") != role:
            changed += 1
        c["role"], c["role_basis"] = role, "agent"
        c["is_test"] = role == "test"
    changed += file_roles.apply(inventory)
    return {"areas": areas, "changed_sites": changed, "cost_usd": cost, "duration_s": duration, "model": model_used,
            "asked": len(todo) + len(files) + len(connections) + int(review), "answered_before": len(areas) - len(todo)}
