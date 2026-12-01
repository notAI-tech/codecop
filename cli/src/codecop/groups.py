"""Scan groups: statements that run together and scan the same table under the same filter.

A dashboard page, a job cycle or a loop body often sends several statements that read the same rows of one table (the
same tenant, the same time window) and differ only in what they compute from them. Each statement alone may be as good
as it can be; together they read those rows N times. The fix is one statement that reads them once (conditional
aggregates, GROUPING SETS, a shared subquery, one fetch then derive): an application change, because the code must
call one query instead of N. One statement that reads the same CTE or subquery twice is the same waste inside one
statement (ClickHouse evaluates a CTE once per reference): a group of one.

How "run together" is known (`run_together[]`, and `confidence`, the strongest of them):

  loop          the statements run in the same loop body, every turn (inventory `loop_context`)     code_path_traced / _guessed
  entry_point   one entry point (a route, a job, an activity) reaches them (inventory `origins`)     code_path_traced / _guessed
  function      the same function sends them (off by default: such statements are often alternative branches)
  counts        production shapes whose run counts agree within a tolerance, from the same client   counts_agree
  one_statement a CTE or subquery read twice in one statement                                       one_statement

Inside each such set, members must scan the same table with a shared filter: the predicates of each scan (parsed by
sqlinfo.scan_filters, never matched as text) that all members have, with at least `min_shared_predicates` of them and,
by default, an equality (the tenant). Statements from code, ORM translations and the statements production ran
(`sql_from`, `located`, as observed.py labels them) all qualify; a code site and the production shape it was matched to
are one member.

Load, when a query log was pulled: per member and summed, each shape counted once in a group; a shape that is a member
of several groups is flagged (`shared_with`), and the summary counts the bytes of all groups once.

Every threshold is a setting under `[groups]` in codecop.toml (DEFAULTS). Nothing here sends a literal value, a database or
a host name: predicates are normalized text (every value `?`), tables are named without their database.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from . import sqlinfo

SCHEMA_VERSION = 1
FILE = "groups.json"

DEFAULTS = {
    "min_members_loop": 2,              # statements of one loop body on one table and filter
    "min_members_entry_point": 3,       # ... under one entry point (two were mostly a count and its page, or two branches)
    "min_members_function": 2,          # ... in one function, when use_same_function is on
    "min_members_counts": 2,            # production shapes whose run counts agree
    "max_entry_point_selects": 60,      # an entry point reaching more selects on one table is a dispatcher of several views
    "max_entry_point_hop": 4,           # calls between an entry point and a statement (deeper: reachable, not called on every request)
    "max_entry_point_functions": 3,     # members from more functions than this: a route that dispatches to one of several views
    "max_loop_hop": 3,                  # calls between a loop body and a statement it runs (deeper: another branch of the work, mostly)
    "together_tolerance": 0.01,         # run counts within 1% of the smallest fire together
    "together_slack_runs": 1,           # ... plus this many runs (38 and 39 agree)
    "together_min_runs": 10,            # shapes run fewer times are not grouped by their counts
    "min_shared_predicates": 1,         # predicates every member of a group has on the shared table
    "cte_min_refs": 2,                  # a CTE (or a subquery written out again) read at least this often in one statement
    "max_members": 50,                  # members listed per group (`member_count` keeps the full number)
    "max_groups": 1000,
}
BOOL_DEFAULTS = {
    "require_equality": True,           # the shared filter holds an equality (= or IN) to a parameter: the tenant, the key
    "entry_point_aggregates_only": True,  # under an entry point only aggregates count (lists of rows are not combined)
    "loop_aggregates_only": True,       # in a loop body likewise: two lookups by key each turn read other rows each
    "skip_key_lookups": True,           # a shared filter that is only `id = ?` is a lookup of one row by its key, not a scan
    "use_same_function": False,         # statements of one function are often alternative branches
    "together_same_client": True,       # shapes that fire together come from the same client (driver), when the log says
}
LIST_DEFAULTS = {
    "cte_engines": ["clickhouse"],      # engines that evaluate a CTE once per reference (PostgreSQL 12+ materializes one read twice)
}
SOURCES = ("loop", "entry_point", "function", "counts", "one_statement")
CONFIDENCE = ("one_statement", "code_path_traced", "counts_agree", "code_path_guessed")
KINDS = ("shared_scan", "repeated_read")
# member roles: what a member computes from the shared rows (a hook for other rules: a count beside its page)
ROLES = ("aggregate", "count", "page", "rows")
# Other rules may claim a group shape (the count beside a page is another module's rule): fn(group, members) -> label or None.
CLASSIFIERS: list = []


def register_classifier(fn) -> None:
    """Add a classifier: called with each group and its member records; a label it returns goes into `labels`."""
    if fn not in CLASSIFIERS:
        CLASSIFIERS.append(fn)


def settings_of(config: dict | None) -> dict:
    """The `[groups]` table of codecop.toml over the defaults. A value of the wrong type is ignored."""
    out = {**DEFAULTS, **BOOL_DEFAULTS, **{k: list(v) for k, v in LIST_DEFAULTS.items()}}
    for k, v in (config or {}).items():
        if k in DEFAULTS and isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = type(DEFAULTS[k])(v)
        elif k in BOOL_DEFAULTS and isinstance(v, bool):
            out[k] = v
        elif k in LIST_DEFAULTS and isinstance(v, list) and all(isinstance(x, str) for x in v):
            out[k] = list(v)
    return out


def short(name) -> str:
    return str(name or "").replace("`", "").replace('"', "").rsplit(".", 1)[-1].lower()


def _fp(*parts) -> str:
    return "grp_" + hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:12]


# --------------------------------------------------------------------------- members

class Unit:
    """One statement: a code site, a production shape, or both when the site was matched to that one shape."""

    def __init__(self, key: str):
        self.key = key
        self.site_ids: list[str] = []
        self.hash: str | None = None
        self.engine = ""
        self.sql_from = "code"
        self.located = "site"
        self.file = self.symbol = ""
        self.line = 0
        self.text = ""
        self.measured: dict | None = None
        self.agents: tuple = ()
        self._info: dict | None = None
        self.verified = True

    @property
    def info(self) -> dict:
        if self._info is None:
            self._info = sqlinfo.scan_filters(self.text, self.engine)
        return self._info

    def predicates(self, table: str) -> dict[str, dict]:
        out = {}
        for s in self.info["scans"]:
            if s["table"] == table:
                for p in s["predicates"]:
                    out.setdefault(p["text"], p)
        return out

    def tables(self) -> list[str]:
        return sorted({s["table"] for s in self.info["scans"]})

    def role(self) -> str:
        info = self.info
        if info["aggregate"]:
            return "count" if re.match(r"^\s*SELECT\s+count\s*\(\s*\*?\s*\)\s*(?:AS\s+\w+\s*)?FROM\b", self.text or "", re.I) else "aggregate"
        return "page" if info["limit"] else "rows"

    def record(self) -> dict:
        r = {"key": self.key, "site_ids": self.site_ids[:5], "sql_from": self.sql_from, "located": self.located, "engine": self.engine}
        if self.hash:
            r["hash"] = self.hash
        if self.file:
            r.update(file=self.file, line=self.line, symbol=self.symbol)
        r["role"] = self.role()
        if self.measured:
            r["measured"] = dict(self.measured)
        return r


def _measured(q: dict, total: int, window) -> dict:
    keep = {"executions": int(q.get("executions") or 0), "read_bytes": int(q.get("read_bytes") or 0),
            "share_of_read_bytes": round(int(q.get("read_bytes") or 0) / total, 6) if total else None, "window_hours": window}
    for k in ("bytes_read_per_run", "rows_read_per_run", "rows_returned_per_run", "no_result_share"):
        if q.get(k) is not None:
            keep[k] = q[k]
    return keep


def _agents(db_dir: Path | None) -> dict[tuple[str, str], tuple]:
    """(engine, shape hash) -> the client drivers that sent it, when the pull recorded them (db_workload.json)."""
    if db_dir is None:
        return {}
    p = Path(db_dir) / "db_workload.json"
    if not p.exists():
        return {}
    try:
        w = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    out = {}
    for engine, conn in (w.get("connections") or {}).items():
        for q in conn.get("queries") or []:
            c = q.get("clients") or {}
            if isinstance(c, dict) and c.get("agents"):
                out[(engine, str(q.get("hash")))] = tuple(sorted(str(a).split(" ")[0] for a in c["agents"]))
    return out


def units_of(inventory: dict, workloads: list, agents: dict | None = None) -> tuple[dict[str, Unit], dict[str, str]]:
    """Every select statement as a unit: {key: unit}, and site id -> key."""
    agents = agents or {}
    units: dict[str, Unit] = {}
    by_site: dict[str, str] = {}
    site_shapes: dict[str, tuple] = {}       # site id -> (workload, its shape hashes)
    shape_sites: dict[tuple, list] = {}
    for w in workloads:
        for sid, row in w.sites.items():
            site_shapes.setdefault(sid, (w, [str(h) for h in row.get("hashes") or []]))
        for q in w.queries:
            shape_sites[(w.engine, str(q.get("hash")))] = [i for i in q.get("site_ids") or [] if q.get("match") in ("exact", "template")]
    sites = {str(s.get("id")): s for s in inventory.get("call_sites") or []}
    for s in inventory.get("call_sites") or []:
        if s.get("is_test") or s.get("statement") != "select" or not s.get("sql"):
            continue
        sid = str(s.get("id"))
        got = site_shapes.get(sid)
        one = got and len(got[1]) == 1 and shape_sites.get((got[0].engine, got[1][0])) == [sid]
        key = f"shape:{got[0].engine}:{got[1][0]}" if one else f"site:{sid}"
        u = units.setdefault(key, Unit(key))
        u.site_ids.append(sid)
        u.engine = s.get("engine") or u.engine
        u.sql_from = "orm" if s.get("orm") else "code"
        u.located = "site"
        u.file, u.line, u.symbol = s.get("file") or "", int(s.get("line") or 0), s.get("symbol") or ""
        u.text = s.get("sql") or ""
        if got:
            w, hashes = got
            rows = [q for q in w.queries if str(q.get("hash")) in hashes]
            if rows:
                total = {"executions": sum(int(q.get("executions") or 0) for q in rows), "read_bytes": sum(int(q.get("read_bytes") or 0) for q in rows)}
                u.measured = {**_measured(rows[0] if len(rows) == 1 else total, w.total_bytes, w.window_hours), "shapes": len(rows)}
                if one:
                    u.hash = hashes[0]
                    u.agents = agents.get((w.engine, hashes[0]), ())
                    text = w.texts.get(hashes[0]) or ""
                    if "«" in u.text and text:
                        u.text = text           # the code holds a template; production's statement is whole
        by_site[sid] = key
    for w in workloads:
        for q in w.queries:
            h = str(q.get("hash"))
            key = f"shape:{w.engine}:{h}"
            if key in units:
                continue
            # a place, even when the match is partial: `located` says how sure it is
            sids = shape_sites.get((w.engine, h)) or [str(i) for i in q.get("site_ids") or []]
            u = units.setdefault(key, Unit(key))
            u.hash, u.engine, u.sql_from = h, w.engine, "query_log"
            u.located = q.get("match") if q.get("match") in ("exact", "template", "tag", "part", "likely") else "none"
            u.site_ids = list(sids)
            u.text = w.texts.get(h) or ""
            first = sites.get(sids[0]) if sids else None
            if first:
                u.file, u.line, u.symbol = first.get("file") or "", int(first.get("line") or 0), first.get("symbol") or ""
            u.measured = {**_measured(q, w.total_bytes, w.window_hours), "shapes": 1}
            u.agents = agents.get((w.engine, h), ())
    return units, by_site


# --------------------------------------------------------------------------- detection

def _shared(members: list[Unit], table: str, cfg: dict) -> dict[str, dict] | None:
    common: dict[str, dict] | None = None
    for u in members:
        p = u.predicates(table)
        common = dict(p) if common is None else {k: v for k, v in common.items() if k in p}
        if not common:
            return None
    if common is None or len(common) < cfg["min_shared_predicates"]:
        return None
    if cfg["require_equality"] and not any(p["equality"] and p.get("parameter", True) for p in common.values()):
        return None         # the tenant, the key: an equality to a value the caller passes, not only a literal of the code
    if cfg["skip_key_lookups"] and all(p["column"] in ("id", "pk", "uuid") and p["equality"] for p in common.values()):
        return None
    return common


def _cluster(members: list[Unit], table: str, cfg: dict, least: int) -> list[tuple[list[Unit], dict]]:
    """Greedy: the heaviest member first, then every member that keeps a qualifying shared filter."""
    rest = sorted(members, key=lambda u: (-((u.measured or {}).get("read_bytes") or 0), u.key))
    out = []
    while len(rest) >= least:
        group = [rest[0]]
        shared = _shared(group, table, cfg)
        if shared is None:
            rest = rest[1:]
            continue
        for u in rest[1:]:
            if u.file and any((u.file, u.line) == (x.file, x.line) for x in group):
                continue        # texts of one call site (a builder's branches) are one statement, not several
            got = _shared(group + [u], table, cfg)
            if got is not None:
                group.append(u)
                shared = got
        if len(group) >= least:
            out.append((group, shared))
        rest = [u for u in rest if u not in group]
    return out


def _code_sets(inventory: dict, units: dict[str, Unit], by_site: dict[str, str], cfg: dict,
               unit_entries: dict[str, set]) -> list[tuple[str, str, list[Unit], bool]]:
    """(source, place, members, traced) from the code: the same loop body, entry point, or function."""
    loops: dict[tuple, set] = defaultdict(set)
    entries: dict[tuple, set] = defaultdict(set)
    functions: dict[tuple, set] = defaultdict(set)
    guessed: set = set()
    for s in inventory.get("call_sites") or []:
        sid = str(s.get("id"))
        key = by_site.get(sid)
        if key is None:
            continue
        for lp in s.get("loop_context") or []:
            if int(lp.get("hop") or 0) > cfg["max_loop_hop"]:
                continue
            place = ("loop", lp.get("file") or "", int(lp.get("line") or 0), lp.get("function") or "")
            loops[place].add(key)
            if lp.get("verified") is False or (isinstance(lp.get("driver"), dict) and lp["driver"].get("verified") is False):
                guessed.add((place, key))
        certain = s.get("origin_count_certain")
        for o in s.get("origins") or []:
            if o.get("kind") in (None, "test"):
                continue
            place = ("entry_point", o.get("kind") or "", o.get("name") or "", o.get("file") or "", int(o.get("line") or 0))
            unit_entries[key].add(place)        # every entry point, however deep: what tells two jobs apart
            if o.get("hops") is not None and int(o.get("hops") or 0) > cfg["max_entry_point_hop"]:
                continue
            entries[place].add(key)
            if o.get("verified") is False or (certain is not None and certain < int(s.get("origin_count") or 0)):
                guessed.add((place, key))
        if cfg["use_same_function"] and s.get("symbol"):
            functions[("function", s.get("file") or "", s.get("symbol") or "")].add(key)
    for place, keys in entries.items():
        for k in keys:
            unit_entries[k].add(place)
    out = []
    for source, sets in (("loop", loops), ("entry_point", entries), ("function", functions)):
        for place, keys in sets.items():
            members = [units[k] for k in sorted(keys)]
            traced = not any((place, k) in guessed for k in keys)
            out.append((source, place, members, traced))
    return out


def _split_by_entry_points(members: list[Unit], entry_points: dict[str, set]) -> list[list[Unit]]:
    """Shapes whose counts agree but whose code is reached from different entry points (two jobs that happen to run as
    often) are not one cycle: the members are split into sets that share an entry point; a member whose entry points
    are not known joins each set."""
    known = [u for u in members if entry_points.get(u.key)]
    unknown = [u for u in members if not entry_points.get(u.key)]
    parts: list[tuple[set, list[Unit]]] = []
    for u in known:
        eps = set(entry_points[u.key])
        joined = [p for p in parts if p[0] & eps]
        merged_eps, merged = set(eps), [u]
        for p in joined:
            merged_eps |= p[0]
            merged += p[1]
            parts.remove(p)
        parts.append((merged_eps, merged))
    if not parts:
        return [members]
    return [p[1] + unknown for p in parts]


def _count_sets(units: dict[str, Unit], cfg: dict, entry_points: dict[str, set] | None = None) -> list[tuple[str, str, list[Unit], bool]]:
    """Production shapes whose run counts agree (and that came from the same client, when the log says)."""
    hot = [u for u in units.values() if u.hash and u.measured and u.measured["executions"] >= cfg["together_min_runs"]]
    by_client: dict[tuple, list[Unit]] = defaultdict(list)
    for u in hot:
        by_client[(u.engine, u.agents if cfg["together_same_client"] else ())].append(u)
    out = []
    for (engine, client), us in by_client.items():
        us.sort(key=lambda u: u.measured["executions"])
        cur: list[Unit] = []
        for u in us + [None]:
            if u is not None and cur and u.measured["executions"] <= cur[0].measured["executions"] * (1 + cfg["together_tolerance"]) + cfg["together_slack_runs"]:
                cur.append(u)
                continue
            if len(cur) >= 2:
                for part in _split_by_entry_points(cur, entry_points or {}):
                    if len(part) >= 2:
                        out.append(("counts", ("counts", engine, cur[0].measured["executions"], cur[-1].measured["executions"]), part, True))
            cur = [u] if u is not None else []
    return out


TABLE_NAME = re.compile(r"^(?!.*__qp\d+__)[a-z_][\w$]*$")       # not a run-time part standing for a name
LEAST = {"loop": "min_members_loop", "entry_point": "min_members_entry_point", "function": "min_members_function", "counts": "min_members_counts"}


def catalog_tables(db_dir) -> dict[str, set[str]] | None:
    """engine -> table names of the pulled catalog, without their database; None without a catalog."""
    if db_dir is None or not (Path(db_dir) / "db_catalog.json").exists():
        return None
    try:
        cat = json.loads((Path(db_dir) / "db_catalog.json").read_text())
    except (OSError, ValueError):
        return None
    out: dict[str, set[str]] = {}
    for engine, c in (cat.get("connections") or {}).items():
        out.setdefault(c.get("engine") or engine, set()).update(short(t.get("name")) for t in c.get("tables") or [] if t.get("name"))
    return out


def detect(inventory: dict, workloads: list | None = None, settings: dict | None = None, db_dir=None,
           known_tables: dict[str, set] | None = None) -> dict:
    """groups.json: every scan group, what each member loads, and the bytes of all groups counted once.

    `known_tables`: engine -> the real catalog's tables. With it, a table the catalog of that engine does not hold (a temporary table the job creates) is
    not a shared scan: reading it twice is cheap and the catalog can not say how big it is."""
    cfg = settings_of(settings)
    if known_tables is None:
        known_tables = catalog_tables(db_dir) or {}
    workloads = workloads or []
    units, by_site = units_of(inventory, workloads, _agents(db_dir))
    found: dict[tuple, dict] = {}
    set_aside: dict[str, int] = defaultdict(int)
    unit_entries: dict[str, set] = defaultdict(set)
    code_sets = _code_sets(inventory, units, by_site, cfg, unit_entries)
    for source, place, members, traced in code_sets + _count_sets(units, cfg, unit_entries):
        least = cfg[LEAST[source]]
        if len(members) < least:
            continue
        per_table: dict[tuple, list[Unit]] = defaultdict(list)
        for u in members:
            if not u.info["parse_ok"]:
                continue
            if source in ("entry_point", "function") and cfg["entry_point_aggregates_only"] and not u.info["aggregate"]:
                continue
            if source == "loop" and cfg["loop_aggregates_only"] and not u.info["aggregate"]:
                continue
            for t in u.tables():
                if not TABLE_NAME.match(t):
                    continue
                known = known_tables.get(u.engine)
                if known is not None and t not in known:
                    set_aside["table_not_in_catalog"] += 1
                    continue
                per_table[(u.engine, t)].append(u)      # a ClickHouse and a PostgreSQL branch of one route are alternatives
        for (_, table), us in per_table.items():
            if source == "entry_point" and len(us) > cfg["max_entry_point_selects"]:
                set_aside["entry_point_reaches_many"] += 1
                continue
            for group, shared in _cluster(us, table, cfg, least):
                if source == "entry_point" and len({(u.file, u.symbol) for u in group}) > cfg["max_entry_point_functions"]:
                    set_aside["entry_point_dispatches"] += 1
                    continue
                # the same members over several tables (a join, a CTE per table) are one group: the first table is the
                # one with the most shared predicates, the others are listed
                key = ("scan", tuple(sorted(u.key for u in group)))
                g = found.setdefault(key, {"table": table, "members": group, "shared": shared, "run_together": [], "also_tables": []})
                if table != g["table"]:
                    if len(shared) > len(g["shared"]):
                        g["also_tables"].append(g["table"])
                        g["table"], g["shared"] = table, shared
                    elif table not in g["also_tables"]:
                        g["also_tables"].append(table)
                entry = {"source": source, **_place(place),
                         "confidence": "counts_agree" if source == "counts" else "code_path_traced" if traced else "code_path_guessed"}
                if entry not in g["run_together"]:
                    g["run_together"].append(entry)
    # a CTE or a subquery read twice in one statement: a group of one
    for u in units.values():
        if not u.text or not u.info["parse_ok"]:
            continue
        # an engine that evaluates a CTE per reference; elsewhere only one written NOT MATERIALIZED is read again
        per_reference = (u.engine or u.info["dialect"]) in cfg["cte_engines"]
        known = known_tables.get(u.engine)
        real = (lambda ts, known=known: [t for t in ts if TABLE_NAME.match(t) and (known is None or t in known)])
        reads = [(name, {**r, "tables": real(r["tables"])}) for name, r in u.info["cte_reads"].items() if r["reads"] >= cfg["cte_min_refs"]
                 and real(r["tables"]) and (per_reference or r.get("materialized") is False)]
        subs = [{**r, "tables": real(r["tables"])} for r in u.info["repeated_subqueries"] if r["reads"] >= cfg["cte_min_refs"] and real(r["tables"])]
        for name, r in reads:
            key = (r["tables"][0], (u.key,), "cte", name)
            found[key] = {"table": r["tables"][0], "members": [u], "shared": {}, "kind": "repeated_read",
                          "repeated": {"what": "cte", "name": name, "reads": r["reads"], "tables": r["tables"]},
                          "run_together": [{"source": "one_statement", "confidence": "one_statement"}]}
        for i, r in enumerate(subs):
            key = (r["tables"][0], (u.key,), "subquery", i)
            found[key] = {"table": r["tables"][0], "members": [u], "shared": {}, "kind": "repeated_read",
                          "repeated": {"what": "subquery", "reads": r["reads"], "tables": r["tables"]},
                          "run_together": [{"source": "one_statement", "confidence": "one_statement"}]}
    groups = [_group_out(g, cfg) for g in found.values()]
    groups.sort(key=lambda g: (-(g["measured"] or {}).get("read_bytes", 0), CONFIDENCE.index(g["confidence"]), -g["member_count"], g["fingerprint"]))
    groups = groups[: cfg["max_groups"]]
    seen_fp: dict[str, int] = defaultdict(int)
    for g in groups:
        seen_fp[g["fingerprint"]] += 1
        if seen_fp[g["fingerprint"]] > 1:
            g["fingerprint"] += f"~{seen_fp[g['fingerprint']]}"
    # each shape once: a member of several groups is flagged, and the total counts it once
    owners: dict[str, list[str]] = defaultdict(list)
    for i, g in enumerate(groups, 1):
        g["id"] = f"G-{i:03d}"
        for m in g["members"]:
            owners[m["key"]].append(g["id"])
    for g in groups:
        for m in g["members"]:
            others = [x for x in owners[m["key"]] if x != g["id"]]
            if others:
                m["shared_with"] = others[:10]
        if any(m.get("shared_with") for m in g["members"]):
            g["notes"].append("members_shared_with_other_groups")
        labels = [lab for fn in CLASSIFIERS for lab in [fn(g, g["members"])] if lab]
        if labels:
            g["labels"] = labels
    once: dict[str, dict] = {}
    for g in groups:
        for m in g["members"]:
            if m.get("measured"):
                once.setdefault(m["key"], m["measured"])
    totals = [w.total_bytes for w in workloads if w.total_bytes]
    read_once = sum(int(m.get("read_bytes") or 0) for m in once.values())
    summary = {"groups": len(groups), "by_kind": {k: sum(1 for g in groups if g["kind"] == k) for k in KINDS if any(g["kind"] == k for g in groups)},
               "by_confidence": {c: sum(1 for g in groups if g["confidence"] == c) for c in CONFIDENCE if any(g["confidence"] == c for g in groups)},
               "by_source": {s: sum(1 for g in groups if any(r["source"] == s for r in g["run_together"])) for s in SOURCES
                             if any(r["source"] == s for g in groups for r in g["run_together"])},
               "measured_groups": sum(1 for g in groups if g["measured"]), "members_measured": len(once),
               "read_bytes_once": read_once, "share_of_read_bytes_once": round(read_once / sum(totals), 6) if totals else None,
               "set_aside": dict(set_aside)}
    return {"schema_version": SCHEMA_VERSION, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "settings": cfg, "window_hours": next((w.window_hours for w in workloads if w.window_hours), None),
            "summary": summary, "groups": groups}


def _place(place: tuple) -> dict:
    kind = place[0]
    if kind == "loop":
        return {"file": place[1], "line": place[2], "function": place[3]}
    if kind == "entry_point":
        return {"kind": place[1], "name": place[2], "file": place[3], "line": place[4]}
    if kind == "function":
        return {"file": place[1], "function": place[2]}
    if kind == "counts":
        return {"runs_min": place[2], "runs_max": place[3]}
    return {}


def _group_out(g: dict, cfg: dict) -> dict:
    members = [u.record() for u in g["members"]]
    kind = g.get("kind") or "shared_scan"
    best = min((r["confidence"] for r in g["run_together"]), key=CONFIDENCE.index)
    identity = sorted(",".join(sorted(m["site_ids"])) or m.get("hash") or m["key"] for m in members)
    extra = [g["repeated"]["what"], g["repeated"].get("name", "")] if kind == "repeated_read" else []
    measured = None
    rows = [m["measured"] for m in members if m.get("measured")]
    if rows:
        read = sum(int(r.get("read_bytes") or 0) for r in rows)
        shares = [r.get("share_of_read_bytes") for r in rows if r.get("share_of_read_bytes") is not None]
        measured = {"members_measured": len(rows), "executions": sum(int(r.get("executions") or 0) for r in rows), "read_bytes": read,
                    "share_of_read_bytes": round(sum(shares), 6) if shares else None, "window_hours": rows[0].get("window_hours")}
    shared = sorted(g["shared"].values(), key=lambda p: (not p["equality"], p["column"], p["text"]))
    notes = []
    if any(m["sql_from"] == "query_log" and m["located"] == "none" for m in members):
        notes.append("member_not_located_in_code")
    if len({m["engine"] for m in members if m["engine"]}) > 1:
        notes.append("members_on_several_engines")
    return {"fingerprint": _fp(kind, g["table"], *identity, *extra), "kind": kind, "table": g["table"],
            "engine": next((m["engine"] for m in members if m["engine"]), ""),
            "shared_filter": [{"column": p["column"], "op": p["op"], "text": p["text"], "equality": p["equality"]} for p in shared],
            **({"repeated": g["repeated"]} if kind == "repeated_read" else {}),
            **({"also_tables": sorted(set(g["also_tables"]) - {g["table"]})} if g.get("also_tables") else {}),
            "members": members[: cfg["max_members"]], "member_count": len(members),
            "roles": {r: sum(1 for m in members if m["role"] == r) for r in ROLES if any(m["role"] == r for m in members)},
            "run_together": g["run_together"], "confidence": best, "measured": measured, "notes": notes}


# --------------------------------------------------------------------------- files

def stage(out_dir: Path, inventory: dict, settings: dict | None = None) -> dict:
    """Detect from the out dir's inventory and pulled workload, and write groups.json (keeping earlier variants and
    results of groups whose fingerprint is unchanged)."""
    from . import patterns
    db_dir = out_dir if (out_dir / "db_match.json").exists() else out_dir.parent
    data = detect(inventory, patterns.workloads_in(db_dir), settings, db_dir=db_dir)
    path = out_dir / FILE
    if path.exists():
        try:
            old = {g["fingerprint"]: g for g in json.loads(path.read_text()).get("groups") or []}
        except (OSError, ValueError):
            old = {}
        for g in data["groups"]:
            prev = old.get(g["fingerprint"])
            if prev:
                for k in ("agent_variants", "agent_asked"):
                    if prev.get(k) is not None:
                        g[k] = prev[k]
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False))
    return data


def load(out_dir: Path) -> dict | None:
    p = Path(out_dir) / FILE
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None
