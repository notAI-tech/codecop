"""ClickHouse access-path advisor: per table, across every statement CodeCop knows, the smallest set of table changes that
serves the most read load, each proved as a set on the sandbox. Rules only: no agent, no network, no database.

Where the scenario rules (scenarios.py, scenario_bind.py) write one variant per statement, this module asks per table:
which one change serves the most of the table's load. It reads every statement that reads the table (SQL in code,
ORM-translated SQL, the statements production ran with their measured load), and for each read of the table collects
its filters by operator, GROUP BY keys, ORDER BY, the columns it reads, its aggregates and FINAL; then compares them with
the table's sorting key, partition key, skip indexes and projections (real catalog, else the inventory's definitions).

Candidates, by operator and by load, de-duplicated into one minimal set per table (`max_candidates_per_table`):

  skip_index            the type that fits the operator: minmax for ranges, set(N) for few values (N from the profile or
                        the catalog), bloom_filter for many, ngrambf_v1 for LIKE '%x%' and LIKE 'x%', tokenbf_v1 for
                        hasToken, a text index where the server version has one (`text_index_min_version`), bloom on
                        mapKeys / mapValues for map lookups; GRANULARITY tried at every value of `granularities`
  projection            ordered by the prefix the served statements want, holding only the columns they read
  aggregating_projection  GROUP BY (time bucket, few dimensions) of statements that run often and read far more rows than
                        they return: the SQL does not change; the engine picks the projection, which the proof checks
  ordering_key          a re-keyed copy: only when the load-weighted majority of the table's statements want the same
                        prefix, the dedup identity is kept (a permutation of the old key on a deduplicating engine)
  dedup_on_read         FINAL on a Replacing table, by rule: key filters into PREWHERE (scenario_sql.prewhere_keys) or
                        into the FINAL subquery, per-partition merge when every version of a key is in one partition,
                        LIMIT 1 BY / argMax by the sorting key and `_partition_id`, FINAL dropped under aggregates
                        duplicates cannot change (strict: only sorting-key columns are read)

Proof is a set (`hook`, called by `codecop bench` while the tables are loaded): each candidate is built once on the sandbox
table, every statement it claims to serve is measured before and after on the typical and the heavy run (same rows),
and every other runnable statement of the table too (no regression). A statement with no runnable form is "claimed,
not measured" and never counts toward a verified gain. The insert side (writecost.py) is measured for every table-level
candidate that reads less, and blockers.insert_cost_rule decides fixed against trade-off.

Skip indexes mostly do not prune on generated data: whether they do depends on how values sit inside granules. Each
skip-index candidate says on what basis its column's placement was set in the sandbox (`locality_basis`): the sorting
key, the time ranges parts were cut by, a profile expression, unique values (placement does not matter), or values only
(catalog or profile values placed at random: production's placement unknown). On a values-only basis the measured
result, either way, is evidence only ("could not be judged on generated data"), never "no change" as if measured.

Thresholds are settings under `[advisor]` in codecop.toml (DEFAULTS). Output: advisor.json (`table_suggestions[]`, the shape
shared with the PostgreSQL advisor; ClickHouse extras under `engine_detail`).
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from datetime import datetime, timezone

from sqlglot import exp

from . import scenario_sql as Q
from .scenarios import _short, statements as all_statements

SCHEMA_VERSION = 1
FILE = "advisor.json"
ENGINE = "clickhouse"
KINDS = ("skip_index", "projection", "aggregating_projection", "ordering_key", "dedup_on_read")
TABLE_KINDS = ("skip_index", "projection", "aggregating_projection", "ordering_key")
# a new sort order: judged on selected marks where the sandbox's granules are scaled to production's
KEY_ORDER_KINDS = ("projection", "aggregating_projection", "ordering_key")
# the kind as the bench and writecost know it
BENCH_KIND = {"skip_index": "skip_index", "projection": "projection", "aggregating_projection": "projection",
              "ordering_key": "ordering_key", "dedup_on_read": "rewrite"}
PREFIX = "codecop_adv"

DEFAULTS = {
    "max_candidates_per_table": 12,     # candidates kept per table, most load served first
    "max_tables": 200,                  # tables planned, most load first
    "bloom_fpr": 0.01,                  # bloom_filter(false positive rate)
    "set_max_distinct": 1000,           # equality on a column with at most this many distinct values: set(N), else bloom_filter
    "set_max_values": 1000,             # N of set(N) is the column's distinct count, at most this
    "set_lowcardinality_values": 256,   # N for a LowCardinality column whose distinct count is not known
    "tokenbf_bytes": 10240,             # tokenbf_v1(bytes, hashes, seed)
    "tokenbf_hashes": 3,
    "ngram_size": 3,                    # ngrambf_v1(n, bytes, hashes, seed)
    "ngrambf_bytes": 10240,
    "ngrambf_hashes": 3,
    "text_index": True,                 # also try a text index for token search where the server version has one
    "text_index_min_version": "25.9",
    "unique_min_rows_per_value": 0.0,   # distinct >= rows / this many ... see unique_max_rows_per_value
    "unique_max_rows_per_value": 4.0,   # a column with at most this many rows per value is unique enough: placement does not matter
    "projection_max_columns_share": 0.8,  # a projection holding more than this share of the table's columns is a full copy: said
    "agg_max_dimensions": 4,            # GROUP BY keys besides the time bucket
    "agg_min_ratio": 100.0,             # rows read per row returned, for a measured statement
    "agg_min_runs_per_hour": 1.0,       # a measured statement run less often is not pre-aggregated
    "agg_static": True,                 # code statements with no measured load may still be claimed (weight 0)
    "rekey_min_share": 0.5,             # the new key serves at least this share of the table's load ...
    "rekey_min_gain": 0.2,              # ... and this much more than the current key does
    "rekey_min_statements_static": 3,   # with no measured load: at least this many statements gain from it
    "rekey_min_read_bytes": 1_000_000_000,  # with a pull: the table's statements read at least this much in the window
    "projection_over_rekey": 0.9,       # a verified projection with this share of a re-key's gain makes the re-key unnecessary
    "regression_ratio": 1.1,            # a statement the candidate does not serve may read at most this many times what it did
    "min_read_gain": 0.1,               # a candidate reads less when its weighted read is at most 1 - this of the baseline's
    "final_rules": True,                # dedup-on-read rules on Replacing tables read with FINAL
    "max_dedup_statements": 6,          # ... on at most this many statements per table, most load first
    "max_runnable": 60,                 # statements built from production's text for the advisor, heaviest first
    "max_statements_per_table": 20,     # runnable statements of a table measured with each candidate, heaviest first
    "locality_disagree_factor": 2.0,    # a re-key or projection whose sandbox marks and production's row counts differ more: not judged
    "locality_ratio_floor": 0.01,       # ... ratios below this are compared as this (two large gains are not a disagreement)
}
LIST_DEFAULTS = {
    "granularities": [1, 4, 8],
    # aggregates whose state a projection keeps and the engine merges again (with the -If, -OrNull combinators)
    "agg_functions": ["count", "sum", "min", "max", "avg", "uniq", "uniqexact", "uniqcombined", "uniqhll12", "any", "anylast",
                      "argmin", "argmax", "quantile", "quantiles", "median", "grouparray", "groupuniqarray", "topk"],
    # aggregates that duplicates of a row cannot change, over sorting-key columns only (FINAL dropped)
    "duplicate_insensitive": ["min", "max", "uniqexact", "uniq", "uniqcombined", "uniqhll12", "uniqtheta", "groupuniqarray"],
}
BUCKETS = re.compile(r"^(?:tostartof\w+|todate|todate32|todatetime|toyyyymm|toyyyymmdd|toyyyymmddhhmmss|tomonday|toyear|"
                     r"tohour|datetrunc|date_trunc|tostartofinterval|torelative\w+num)$")
KEY_SAFE = {"todate", "todate32", "todatetime", "todatetime64", "tostartofday", "tostartofhour", "tostartofminute", "tostartofmonth",
            "tostartofweek", "tostartofyear", "tostartofquarter", "tostartoffiveminutes", "tostartoffifteenminutes",
            "tostartoftenminutes", "tostartofinterval", "tomonday", "toyyyymm", "toyyyymmdd", "parsedatetimebesteffort",
            "parsedatetime64besteffort", "tounixtimestamp", "identity"}
TOKEN_FUNCS = {"hastoken", "hastokenornull"}
HAS_FUNCS = {"has", "hasany", "hasall"}
TIME_TYPE = Q.TIME_TYPE
NUMERIC = re.compile(r"^(?:Nullable\()?(?:U?Int\d+|Float\d+|Decimal)", re.I)


def settings_of(config: dict | None) -> dict:
    out = {**DEFAULTS, **{k: list(v) for k, v in LIST_DEFAULTS.items()}}
    for k, v in (config or {}).items():
        if k in DEFAULTS:
            d = DEFAULTS[k]
            if isinstance(d, bool):
                if isinstance(v, bool):
                    out[k] = v
            elif isinstance(d, str):
                if isinstance(v, str) and re.fullmatch(r"\d+(?:\.\d+)*", v):
                    out[k] = v
            elif isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                out[k] = type(d)(v)
        elif k == "granularities" and isinstance(v, list) and v and all(isinstance(x, int) and not isinstance(x, bool) and x > 0 for x in v):
            out[k] = sorted(set(v))
        elif k in LIST_DEFAULTS and isinstance(v, list) and all(isinstance(x, str) for x in v):
            out[k] = [x.lower() for x in v]
    return out


def version_at_least(version: str, wanted: str) -> bool:
    def parts(s):
        return [int(x) for x in re.findall(r"\d+", str(s or ""))[:3]] or [0]
    return parts(version) >= parts(wanted)


# ---- what one read of a table does ---------------------------------------------------------------------------------

def _strip(node):
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _col(node, rd, info, single) -> str | None:
    node = _strip(node)
    if isinstance(node, exp.Column):
        name, sub = Q.column_of(node, rd, info, single)
        return name if name and not sub else None
    return None


def _bare_chain(node, rd, info, single) -> tuple[str | None, list[str]]:
    """A column of the table, possibly inside functions over that one column: (column, functions outermost first)."""
    names, col = Q._chain(node, ENGINE)
    if col is None:
        return None, []
    name, sub = Q.column_of(col, rd, info, single)
    return (name, names) if name and not sub else (None, [])


def _no_table_columns(nodes, rd, info, single) -> bool:
    return not any(Q.columns_in(n, rd, info, single) for n in nodes if n is not None)


def _like_kind(pattern) -> str:
    p = _strip(pattern)
    if isinstance(p, exp.Literal) and p.is_string:
        text = str(p.this)
        if text.startswith("%") or text.startswith("_"):
            return "like_infix"
        return "like_prefix" if "%" in text or "_" in text else "eq"
    return "like"           # a pattern the caller supplies: infix is the safe reading


def classify(c, rd, info, single) -> list[dict]:
    """The filters one conjunct puts on this read's table: [{column, op, expr}]. `expr` is the indexed expression when it
    is not the bare column (mapKeys(m), mapValues(m)). Ops: eq, in, range, like_prefix, like_infix, like, token, has,
    map_key, map_value."""
    c = _strip(c)
    if not Q._own(c, rd.select):
        return []
    out = []
    if isinstance(c, exp.Or):
        cols, ok = set(), True
        for part in _or_parts(c):
            part = _strip(part)
            if isinstance(part, exp.EQ):
                col = _col(part.this, rd, info, single) or _col(part.expression, rd, info, single)
                other = part.expression if _col(part.this, rd, info, single) else part.this
                if col and _no_table_columns([other], rd, info, single):
                    cols.add(col)
                    continue
            ok = False
        return [{"column": cols.pop(), "op": "in"}] if ok and len(cols) == 1 else []
    if isinstance(c, (exp.EQ, exp.NullSafeEQ)):
        for side, other in ((c.this, c.expression), (c.expression, c.this)):
            if not _no_table_columns([other], rd, info, single):
                continue
            s = _strip(side)
            col = _col(s, rd, info, single)
            if col:
                return [{"column": col, "op": "eq"}]
            if isinstance(s, exp.Bracket) and isinstance(_strip(s.this), exp.Column):
                m = _col(s.this, rd, info, single)
                if m and re.match(r"(?:Nullable\()?Map\(", info.columns.get(m, "")):
                    return [{"column": m, "op": "map_key", "expr": f"mapKeys({m})"}, {"column": m, "op": "map_value", "expr": f"mapValues({m})"}]
            col, funcs = _bare_chain(s, rd, info, single)
            if col and funcs and all(f in KEY_SAFE for f in funcs):
                return [{"column": col, "op": "range"}]
        return []
    if isinstance(c, exp.In):
        col = _col(c.this, rd, info, single)
        if col and _no_table_columns(list(c.args.get("expressions") or []), rd, info, single):
            return [{"column": col, "op": "in"}]
        return []
    if isinstance(c, (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between)):
        sides = [c.this] if isinstance(c, exp.Between) else [c.this, c.expression]
        others = [c.args.get("low"), c.args.get("high")] if isinstance(c, exp.Between) else None
        for i, side in enumerate(sides):
            rest = others if others is not None else [sides[1 - i]]
            if not _no_table_columns(rest, rd, info, single):
                continue
            s = _strip(side)
            col = _col(s, rd, info, single)
            if col:
                return [{"column": col, "op": "range"}]
            col, funcs = _bare_chain(s, rd, info, single)
            if col and funcs and all(f in KEY_SAFE for f in funcs):
                return [{"column": col, "op": "range"}]
            if isinstance(s, (exp.Anonymous, exp.StrPosition)) and Q.fname(s, ENGINE) in ("position", "strpos", "locate") and isinstance(c, exp.GT):
                args = list(s.iter_expressions())
                col = _col(args[0], rd, info, single) if args else None
                if col:
                    return [{"column": col, "op": "like_infix"}]
        return []
    if isinstance(c, exp.Like):
        col = _col(c.this, rd, info, single)
        if col and _no_table_columns([c.expression], rd, info, single):
            return [{"column": col, "op": _like_kind(c.expression)}]
        return []
    if isinstance(c, exp.ArrayContains):
        col = _col(c.this, rd, info, single)
        if col and _no_table_columns([c.expression], rd, info, single):
            return [_has_filter(col, info)]
        return []
    if isinstance(c, (exp.Anonymous, exp.Func)):
        name = Q.fname(c, ENGINE)
        args = list(c.expressions) if isinstance(c, exp.Anonymous) else list(c.iter_expressions())
        if not args:
            return []
        col = _col(args[0], rd, info, single)
        if not col or not _no_table_columns(args[1:], rd, info, single):
            return []
        if name in TOKEN_FUNCS:
            out.append({"column": col, "op": "token"})
        elif name in HAS_FUNCS:
            out.append(_has_filter(col, info))
        elif name == "mapcontains":
            out.append({"column": col, "op": "map_key", "expr": f"mapKeys({col})"})
        elif name == "startswith":
            out.append({"column": col, "op": "like_prefix"})
        elif name in ("endswith", "multisearchany"):
            out.append({"column": col, "op": "like_infix"})
    return out


MAP_TYPE = re.compile(r"^\s*(?:Nullable\(|LowCardinality\()?Map\(")


def _has_filter(col: str, info) -> dict:
    """has(col, x) / mapContains: on a Map column it looks up a key, and a bloom filter index on the bare Map column is
    refused by the server ("Unexpected type Map(...) of bloom filter index"): it indexes mapKeys(col)."""
    if MAP_TYPE.match(info.columns.get(col, "") or ""):
        return {"column": col, "op": "map_key", "expr": f"mapKeys({col})"}
    return {"column": col, "op": "has"}


def _or_parts(node) -> list:
    node = _strip(node)
    if isinstance(node, exp.Or):
        return _or_parts(node.this) + _or_parts(node.expression)
    return [node]


def _group_items(sel: exp.Select) -> list:
    g = sel.args.get("group")
    if g is None:
        return []
    aliases = {e.alias: e.this for e in sel.expressions if isinstance(e, exp.Alias) and e.alias}
    out = []
    for item in g.expressions:
        if isinstance(item, exp.Column) and not item.table and item.name in aliases:
            out.append(aliases[item.name])
        else:
            out.append(item)
    return out


def shape_of(rd, info, single: bool) -> dict:
    """What one read of `info` does: filters, group keys (with time buckets), order, columns read, aggregates, FINAL."""
    sel = rd.select
    filters, seen = [], set()
    for clause, c in Q.filter_nodes(rd):
        for f in classify(c, rd, info, single):
            key = (f["column"], f["op"], f.get("expr"))
            if key not in seen:
                seen.add(key)
                filters.append({**f, "clause": clause})
    group, bucket_of = [], {}
    for item in _group_items(sel):
        item = _strip(item)
        col = _col(item, rd, info, single)
        if col:
            group.append({"column": col})
            continue
        col, funcs = _bare_chain(item, rd, info, single)
        if col and funcs and BUCKETS.match(funcs[0]):
            group.append({"column": col, "bucket": funcs[0]})
            bucket_of[col] = funcs[0]
        else:
            group.append({"column": None, "other": True})
    order = []
    o = sel.args.get("order")
    for item in (o.expressions if o is not None else []):
        col = _col(item.this if isinstance(item, exp.Ordered) else item, rd, info, single)
        if col:
            order.append(col)
    cols, star = Q.selected_columns(sel, rd, info, single)
    for clause in ("where", "prewhere", "group", "having", "order"):
        node = sel.args.get(clause)
        if node is not None:
            cols |= Q.columns_in(node, rd, info, single)
    if star:
        cols |= set(info.columns)
    aggs = []
    for e_ in sel.expressions:
        for f in e_.find_all(exp.AggFunc, exp.Anonymous, exp.Count, exp.Max, exp.Min, exp.Sum, exp.Avg):
            if f.find_ancestor(exp.Select) is not sel or f.find_ancestor(exp.Window) is not None:
                continue
            n = Q.fname(f, ENGINE)
            base = re.sub(r"(?:if|ornull|orzero|state|merge)+$", "", n) if n not in Q.AGG_NAMES else n
            if n in Q.AGG_NAMES or base in Q.AGG_NAMES:
                aggs.append({"function": n, "base": base, "columns": sorted(Q.columns_in(f, rd, info, single))})
    lim = Q.limit_of(sel)
    return {"filters": filters, "group_by": group, "order_by": order, "columns": sorted(cols), "star": star,
            "aggregates": aggs, "aggregate": Q.is_aggregate(sel, ENGINE), "final": rd.final, "joined": rd.joined or bool(sel.args.get("joins")),
            "limit": lim is not None, "distinct": bool(sel.args.get("distinct")),
            "alias": rd.alias if rd.alias and rd.alias.lower() != rd.table.lower() else ""}


def key_service(filters: list[dict], key: list[str]) -> dict[str, str]:
    """For each sorting-key column the read can use: `used` (the prefix rule: every earlier key column pinned with
    equality or IN; a range ends the prefix)."""
    pinned = {f["column"] for f in filters if f["op"] in ("eq", "in")}
    ranged = {f["column"] for f in filters if f["op"] in ("range", "like_prefix")}
    out = {}
    for k in key:
        if k in pinned:
            out[k] = "used"
            continue
        if k in ranged:
            out[k] = "used"
        break
    return out


def wanted_prefix(filters: list[dict], key: list[str]) -> list[str]:
    """Equality and IN columns (in the order of the current key where they are in it, then by name), then one range
    column: the key prefix that would serve every filter of the read that a key can serve."""
    pos = {k: i for i, k in enumerate(key)}
    eq = sorted({f["column"] for f in filters if f["op"] in ("eq", "in")}, key=lambda c: (pos.get(c, len(pos)), c))
    rng = [f["column"] for f in filters if f["op"] in ("range", "like_prefix") and f["column"] not in eq]
    rng = sorted(dict.fromkeys(rng), key=lambda c: (0 if c in pos else 1, pos.get(c, 0), c))
    return eq + rng[:1]


def served_fraction(filters: list[dict], key: list[str]) -> float:
    """The share of the columns a key could serve for this read (wanted_prefix) that this key uses: 1.0 served, 0.0 the
    key does nothing for it. A statement with no such filter is 0."""
    want = set(wanted_prefix(filters, key))
    return len(want & set(key_service(filters, key))) / len(want) if want else 0.0


def served_by(filters: list[dict], key: list[str]) -> bool:
    """Every filter column a key could serve is used by this key."""
    want = set(wanted_prefix(filters, key))
    return bool(want) and want <= set(key_service(filters, key))


# ---- the statements of each table -------------------------------------------------------------------------------

def _fold(stmts: list[dict]) -> list[dict]:
    """A code statement whose call site production's statement is matched to (exact, template, tag) is that statement:
    one use, with the measured load. Unmatched code statements stay, with no load."""
    covered = defaultdict(list)
    for st in stmts:
        if st["sql_from"] == "query_log" and st["located"] in ("exact", "template", "tag"):
            for sid in st["site_ids"]:
                covered[sid].append(st["ref"])
    out = []
    for st in stmts:
        if st["sql_from"] != "query_log" and st["site_ids"] and covered.get(st["site_ids"][0]):
            continue
        out.append(st)
    return out


def _finding_maps(rank: dict | None, extra: list[dict] | None = None) -> tuple[dict, dict]:
    by_hash, by_site = {}, {}
    for c in list((rank or {}).get("candidates") or []) + list(extra or []):
        o = c.get("observed") or {}
        if o.get("hash"):
            by_hash.setdefault(str(o["hash"]), c)
        elif c.get("sql_from") != "query_log" and c.get("id"):
            by_site.setdefault(str(c["id"]), c)
    return by_hash, by_site


def finding_of(st: dict, by_hash: dict, by_site: dict) -> dict | None:
    if st.get("hash") and str(st["hash"]) in by_hash:
        return by_hash[str(st["hash"])]
    if st["sql_from"] != "query_log":
        return next((by_site[s] for s in st.get("site_ids") or [] if s in by_site), None)
    return None


def existing_from_inventory(inventory: dict | None) -> dict[str, dict]:
    """Skip indexes and projections the repository's DDL adds (CREATE TABLE ... INDEX, ALTER TABLE ... ADD INDEX /
    PROJECTION): the inventory's table definitions do not carry them."""
    out: dict[str, dict] = defaultdict(lambda: {"skip_indexes": [], "projections": []})
    idx = re.compile(r"\bINDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"]?(\w+)[`\"]?\s+(.+?)\s+TYPE\s+(\w+(?:\([^)]*\))?)(?:\s+GRANULARITY\s+(\d+))?", re.I | re.S)
    proj = re.compile(r"\bPROJECTION\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"]?(\w+)[`\"]?\s*\(", re.I)
    for s in (inventory or {}).get("call_sites") or []:
        sql = s.get("sql") or ""
        if s.get("statement") != "ddl" or not re.search(r"\b(?:INDEX|PROJECTION)\b", sql, re.I):
            continue
        m = re.search(r"\b(?:ALTER|CREATE)\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([`\"\w.{}]+)", sql, re.I)
        if not m:
            continue
        table = _short(m.group(1))
        for x in idx.finditer(sql):
            if re.match(r"\s*(?:DROP|MATERIALIZE|CLEAR)\b", sql[max(0, x.start() - 12):x.start()], re.I):
                continue
            out[table]["skip_indexes"].append({"name": x.group(1), "expr": x.group(2).strip(), "type": x.group(3), "granularity": x.group(4) or "1"})
        for x in proj.finditer(sql):
            out[table]["projections"].append({"name": x.group(1)})
    return dict(out)


def _weight(st: dict) -> int:
    return int((st.get("measured") or {}).get("read_bytes") or 0)


def collect(inventory: dict | None, facts=None, rank: dict | None = None, extra: list[dict] | None = None) -> tuple[dict, dict]:
    """(tables, uses): TableInfo per table name; per table the uses (statement × read of that table) with their shape."""
    stmts = _fold(all_statements(inventory, facts, ENGINE))
    stmts = [s for s in stmts if s.get("engine") == ENGINE and s.get("role") not in ("migration", "script", "tooling")]
    tables = Q.tables_from_inventory(inventory or {})
    if facts:
        tables.update(Q.tables_from_catalog(facts, ENGINE))
    for t in (inventory or {}).get("tables") or []:
        info = tables.get(str(t.get("name") or "").split(".")[-1].strip("`\""))
        if info is not None and info.source == "inventory" and not info.create_sql and t.get("engine"):
            # the inventory keeps the engine's arguments apart: a definition the engine rules and the re-key can read
            cols = ", ".join(f"{c['name']} {c.get('type') or 'String'}" for c in t.get("columns") or [] if isinstance(c, dict) and c.get("name"))
            args = " ".join(str(t.get("engine_args") or "").split())
            info.create_sql = (f"CREATE TABLE {info.name} ({cols}) ENGINE = {t['engine']}({args})"
                               + (f" PARTITION BY {t['partition_by']}" if t.get("partition_by") else "")
                               + (f" ORDER BY {t['order_by']}" if t.get("order_by") else ""))
    for name, ex in existing_from_inventory(inventory).items():
        info = tables.get(name)
        if info is not None and info.source != "real catalog":
            info.skip_indexes = list(info.skip_indexes) + ex["skip_indexes"]
            info.projections = list(info.projections) + ex["projections"]
    by_hash, by_site = _finding_maps(rank, extra)
    uses: dict[str, list[dict]] = defaultdict(list)
    for st in stmts:
        p = Q.parse(st["text"], ENGINE)
        if not p.ok:
            continue
        rds = Q.reads(p.tree) + Q.cte_reads(p.tree)
        per_select = defaultdict(int)
        for r in rds:
            per_select[id(r.select)] += 1
        cand = finding_of(st, by_hash, by_site)
        seen = set()
        for rd in rds:
            info = tables.get(rd.table) or tables.get(rd.table.lower()) or \
                next((t for n, t in tables.items() if n.lower() == rd.table.lower()), None)
            if info is None or not re.search(r"MergeTree", info.engine or "", re.I):
                continue
            shape = shape_of(rd, info, per_select[id(rd.select)] == 1)
            key = (info.name, tuple((f["column"], f["op"]) for f in shape["filters"]), shape["final"], tuple(shape["columns"]))
            if key in seen:
                continue
            seen.add(key)
            uses[info.name].append({"ref": st["ref"], "sql_from": st["sql_from"], "located": st["located"], "hash": st.get("hash"),
                                    "site_ids": st["site_ids"], "file": st.get("file"), "line": st.get("line"),
                                    "finding": cand["finding"] if cand else None, "weight": _weight(st),
                                    "measured": {k: v for k, v in (st.get("measured") or {}).items() if k in (
                                        "executions", "read_bytes", "rows_read_per_run", "rows_returned_per_run", "selected_marks_per_run",
                                        "selected_parts_per_run", "share_of_read_bytes", "window_hours", "no_result_share")},
                                    "production_facts": _production_facts(st),
                                    "dynamic": Q.dynamic_filter(rd) or p.dropped, "text": st["text"], "shape": shape})
    return tables, dict(uses)


def _production_facts(st: dict) -> dict:
    """The newer pull fields, read when present: pruning counters, columns read, projections used (realdb pull)."""
    out = {}
    m = st.get("measured") or {}
    for k in ("pruning", "columns_read", "projections_used", "projections", "skip_index_marks", "index_marks"):
        if m.get(k) is not None:
            out[k] = m[k]
    return out


# ---- locality: whether a skip index's sandbox verdict means anything ------------------------------------------------

LOCALITY_MEASURED = ("sorting_key", "time_parts", "profile_expression", "unique_values")
LOCALITY_WORDS = {
    "sorting_key": "the column is in the sorting key: its values sit in granules the same way in the sandbox and in production",
    "time_parts": "the sandbox cuts parts by this time column as rows written over time are",
    "profile_expression": "the agent's profile writes the column as an expression of other columns: placed as described",
    "unique_values": "each value is in a few rows only, so where it sits does not change what the index skips",
    "catalog_only": "values and sizes from the catalog; placed at random in the sandbox: production's placement is not known",
    "agent_values": "values from the agent's profile; placed at random in the sandbox: production's placement is not known",
    "unknown": "the generator's default values, placed at random: production's placement is not known",
}


def column_profile(profile: dict | None, table: str, column: str) -> tuple[dict | None, dict | None]:
    t = next((x for x in (profile or {}).get("tables") or [] if x.get("name") == table), None)
    if t is None:
        return None, None
    return t, next((c for c in t.get("columns") or [] if c.get("name") == column), None)


def distinct_of(profile: dict | None, table: str, column: str, facts=None) -> int | None:
    _, c = column_profile(profile, table, column)
    if c:
        if c.get("distinct"):
            return int(c["distinct"])
        if c.get("kind") == "categorical" and c.get("values"):
            return len(c["values"])
        if c.get("kind") == "constant":
            return 1
    if facts is not None:
        try:
            sampled = facts.sampled(ENGINE, table) or {}
        except Exception:       # a pull without samples
            sampled = {}
        col = (sampled.get("columns") or {}).get(column) if isinstance(sampled.get("columns"), dict) else None
        if isinstance(col, dict) and col.get("distinct"):
            return int(col["distinct"])
    return None


def locality_basis(info, column: str, profile: dict | None, cfg: dict) -> str:
    """On what basis the sandbox placed this column's values in granules (LOCALITY_WORDS)."""
    if column in info.key_cols:
        return "sorting_key"
    t, c = column_profile(profile, info.name, column)
    if column in info.partition_cols or (TIME_TYPE.search(info.columns.get(column, "")) and column in info.time_cols):
        return "time_parts"
    if c and c.get("kind") == "expr" and c.get("sql"):
        return "profile_expression"
    rows = int((t or {}).get("rows") or info.rows or 0)
    if c and (c.get("kind") == "unique" or (c.get("distinct") and rows and rows / max(int(c["distinct"]), 1) <= cfg["unique_max_rows_per_value"])):
        return "unique_values"
    if t is None or c is None:
        return "unknown"
    if t.get("basis") == "catalog, no agent" or c.get("evidence") == "real catalog":
        return "catalog_only"
    return "agent_values"


_UNIT_HOURS = {"second": 1 / 3600, "minute": 1 / 60, "hour": 1, "day": 24, "week": 168, "month": 720, "year": 8760}


def window_hours(text: str) -> float | None:
    """The widest time window a statement states as a literal (`INTERVAL 7 DAY`, `toIntervalHour(6)`, `subtractDays(now(),
    30)`), in hours; None when its bound is a parameter or there is none."""
    found = []
    for m in re.finditer(r"\bINTERVAL\s+'?(\d+)'?\s+(SECOND|MINUTE|HOUR|DAY|WEEK|MONTH|YEAR)S?\b", text or "", re.I):
        found.append(int(m.group(1)) * _UNIT_HOURS[m.group(2).lower()])
    for m in re.finditer(r"\b(?:toInterval|subtract|add)(Second|Minute|Hour|Day|Week|Month|Year)s?\s*\(\s*(?:[^(),]*\(\s*\)\s*,\s*)?(\d+)\s*\)",
                         text or "", re.I):
        found.append(int(m.group(2)) * _UNIT_HOURS[m.group(1).lower()])
    return round(max(found), 3) if found else None


def production_of(res: dict, cfg: dict) -> dict:
    """One locality result (realdb/locality.py) as a suggestion carries it: status, ratio with its spread, floor, the
    granules before and after, parts and rows counted, window, granule basis. Counts and ratios only."""
    from .realdb import locality
    out = {"status": res.get("status"), "statement_id": res.get("statement_id")}
    if res.get("reason"):
        out["reason"] = str(res["reason"])[:200]
    read = locality.read(res, 3, float(cfg.get("bloom_fpr") or 0.01))
    if read:
        out.update({k: read[k] for k in ("ratio", "spread", "floor", "before", "after", "probes", "basis", "by_rank", "thresholds",
                                         "parts_in_scope") if read.get(k) is not None})
    for k in ("window_hours", "window_basis", "granule_basis", "estimate", "joined_by", "shared_with"):
        if res.get(k) is not None:
            out[k] = res[k]
    if res.get("parts"):
        out["counted_over"] = {k: res["parts"].get(k) for k in ("parts", "rows", "parts_in_scope", "rows_in_scope", "cut", "basis")}
    if res.get("cost"):
        out["cost"] = {k: v for k, v in res["cost"].items() if k in ("wall_s", "cpu_s_server", "cpu_s_upper_bound", "read_rows", "memory_bytes")}
    return out


def attach_production(suggestions: list[dict], facts, cfg: dict, plans: list[dict] | None = None) -> None:
    """Each suggestion counted on production by `codecop db pull --locality` (db_locality.json beside the pulled files)
    carries that answer in engine_detail.production: matched by fingerprint, else by what was counted (the same
    statement over the same table, columns, key prefixes and window: locality.count_key), for a suggestion whose DDL
    changed where the count does not look (a projection's columns after its pinned prefix, a re-advise on a newer pull)."""
    from .realdb import locality
    out_dir = getattr(facts, "out_dir", None) if facts else None
    got = locality.load(out_dir) if out_dir else None
    found = locality.by_fingerprint(got)
    by_count = locality.by_count_key(got)
    if by_count and plans is not None and getattr(facts, "catalog", None):
        from .realdb import PULL_DEFAULTS
        missing = [s for s in suggestions if s["fingerprint"] not in found]
        used = {k: v for k, v in PULL_DEFAULTS.items() if k.startswith("locality")}
        used.update({k: v for k, v in (got.get("settings") or {}).items() if k in used})     # the pull's own window
        reqs, _ = locality.requests({"tables": plans, "table_suggestions": missing}, facts.catalog, used)
        for req in reqs:
            r = by_count.get(locality.count_key(req))
            if r is not None:
                found[req["fingerprint"]] = {**r, "joined_by": "count_key"}
    trials = {}
    if out_dir:
        import json
        from pathlib import Path
        p = Path(out_dir) / locality.TRIAL_FILE
        try:
            trials = (json.loads(p.read_text()).get("trials") or {}) if p.exists() else {}
        except (OSError, ValueError):
            trials = {}
    for s in suggestions:
        r = found.get(s["fingerprint"])
        if r is not None:
            s["engine_detail"]["production"] = production_of(r, cfg)
        t = trials.get(s["fingerprint"])
        if t is not None:       # the user's trial on one partition (codecop apply --trial, then --trial-compare): counts only
            s["engine_detail"]["production_trial"] = {k: t.get(k) for k in ("status", "reason", "ratio", "runs_trial", "runs_neighbour",
                                                                            "window_hours") if t.get(k) is not None}


# ---- candidates -------------------------------------------------------------------------------------------------

INDEXABLE = {"eq", "in", "range", "like_prefix", "like_infix", "like", "token", "has", "map_key", "map_value"}


def index_type(info, f: dict, profile: dict | None, cfg: dict, version: str, facts=None) -> list[tuple[str, str]]:
    """[(type, why)] for one filter, in order of preference (a text index is tried beside tokenbf_v1)."""
    col, op = f["column"], f["op"]
    ctype = info.columns.get(col, "")
    if op == "range":
        return [("minmax", "a range filter")]
    if op in ("like_prefix", "like_infix", "like"):
        if re.search(r"String", ctype):
            return [(f"ngrambf_v1({cfg['ngram_size']}, {cfg['ngrambf_bytes']}, {cfg['ngrambf_hashes']}, 0)", "LIKE: n-grams of the pattern")]
        return []
    if op == "token":
        out = [(f"tokenbf_v1({cfg['tokenbf_bytes']}, {cfg['tokenbf_hashes']}, 0)", "token search")]
        if cfg["text_index"] and version and version_at_least(version, cfg["text_index_min_version"]):
            out.append(("text(tokenizer = 'splitByNonAlpha')", "token search, the server's text index"))
        return out
    if op in ("has", "map_key", "map_value"):
        if MAP_TYPE.match(ctype) and not (f.get("expr") or "").lower().startswith(("mapkeys(", "mapvalues(")):
            return []           # the server builds no bloom filter on a bare Map column: only on mapKeys / mapValues of it
        return [(f"bloom_filter({cfg['bloom_fpr']})", "array or map lookup")]
    if MAP_TYPE.match(ctype) and not f.get("expr"):
        return []               # eq / in on a whole Map column: no skip index type takes a Map
    if op in ("eq", "in"):
        n = distinct_of(None if profile is None else profile, info.name, col, facts)
        if n is None and "LowCardinality" in ctype:
            return [(f"set({cfg['set_lowcardinality_values']})", "few values (a LowCardinality column)")]
        if n is not None and n <= cfg["set_max_distinct"]:
            return [(f"set({max(1, min(n, int(cfg['set_max_values'])))})", f"few values ({n} distinct)")]
        if NUMERIC.match(ctype) and n is None:
            return [("minmax", "a number compared for equality")]
        return [(f"bloom_filter({cfg['bloom_fpr']})", "many values" + (f" ({n} distinct)" if n else ""))]
    return []


def _fp(*parts) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:12]


def _idx_name(expr: str, typ: str) -> str:
    return f"{PREFIX}_{re.sub(r'[^A-Za-z0-9]+', '_', expr).strip('_')[:40]}_{typ.split('(')[0]}"


def _existing_index(info, expr: str) -> dict | None:
    norm = lambda s: re.sub(r"[\s`\"]", "", str(s or "")).lower()    # noqa: E731
    return next((i for i in info.skip_indexes if norm(i.get("expr")) == norm(expr)), None)


def _serves(use: dict, weight_total: int, measured_any: bool) -> dict:
    return {"statement": use["ref"], "finding": use.get("finding"), "sql_from": use["sql_from"], "located": use["located"],
            "file": use.get("file"), "line": use.get("line"), "site_ids": use.get("site_ids") or [],
            "weight": use["weight"], "weight_share": round(use["weight"] / weight_total, 6) if weight_total else None,
            "weight_basis": "measured" if measured_any else "static", "claimed": True}


def skip_index_candidates(info, uses: list[dict], profile, cfg, version, facts=None) -> list[dict]:
    groups: dict[tuple, dict] = {}
    for u in uses:
        sh = u["shape"]
        served = key_service(sh["filters"], info.sorting_key)
        for f in sh["filters"]:
            if f["op"] not in INDEXABLE or f["column"] in served:
                continue
            if f["column"] == (info.sorting_key or [None])[0]:
                continue
            expr = f.get("expr") or f["column"]
            if _existing_index(info, expr):
                continue
            for typ, why in index_type(info, f, profile, cfg, version, facts):
                g = groups.setdefault((expr, typ), {"expr": expr, "column": f["column"], "type": typ, "why": why, "ops": set(), "uses": []})
                g["ops"].add(f["op"])
                if u not in g["uses"]:
                    g["uses"].append(u)
    out = []
    for g in groups.values():
        basis = locality_basis(info, g["column"], profile, cfg)
        name = _idx_name(g["expr"], g["type"])
        trials = [{"granularity": n, "ddl": [f"ALTER TABLE {info.name} ADD INDEX {name} {g['expr']} TYPE {g['type']} GRANULARITY {n}",
                                             f"ALTER TABLE {info.name} MATERIALIZE INDEX {name}"]} for n in cfg["granularities"]]
        out.append({"kind": "skip_index", "table": info.name, "uses": g["uses"], "ddl": trials[0]["ddl"], "trials": trials,
                    "engine_detail": {"index": name, "expr": g["expr"], "column": g["column"], "type": g["type"], "why": g["why"],
                                      "operators": sorted(g["ops"]), "granularities": list(cfg["granularities"]),
                                      "locality_basis": basis, "locality": LOCALITY_WORDS[basis],
                                      "measurable": basis in LOCALITY_MEASURED}})
    return out


def _rest_of_key(prefix: list[str], key: list[str]) -> list[str]:
    return list(prefix) + [k for k in key if k not in prefix]


def projection_candidates(info, uses: list[dict], cfg) -> list[dict]:
    """Projections ordered by a prefix the statements want and the key does not serve, holding only the columns the
    statements they serve read. FINAL reads are left out: the engine does not use a projection under FINAL."""
    by_prefix: dict[tuple, list[dict]] = defaultdict(list)
    for u in uses:
        sh = u["shape"]
        if sh["final"] or not sh["filters"] or served_by(sh["filters"], info.sorting_key):
            continue
        pre = tuple(wanted_prefix(sh["filters"], info.sorting_key))
        if not pre or list(pre) == info.sorting_key[:len(pre)]:
            continue
        by_prefix[pre].append(u)
    # a statement whose prefix starts another's is served by the longer one too
    merged: dict[tuple, list[dict]] = {}
    for pre in sorted(by_prefix, key=lambda p: -len(p)):
        host = next((m for m in merged if m[:len(pre)] == pre), None)
        merged.setdefault(host or pre, []).extend(by_prefix[pre])
    out = []
    n_cols = max(len(info.columns), 1)
    for pre, us in merged.items():
        cols = sorted(set(pre) | {c for u in us for c in u["shape"]["columns"]})
        full = len(cols) / n_cols > cfg["projection_max_columns_share"] or any(u["shape"]["star"] for u in us)
        name = f"{PREFIX}_p_{_fp(info.name, pre)[:8]}"
        body = f"SELECT {', '.join(cols) if not full else '*'} ORDER BY ({', '.join(pre)})"
        out.append({"kind": "projection", "table": info.name, "uses": us,
                    "ddl": [f"ALTER TABLE {info.name} ADD PROJECTION {name} ({body})", f"ALTER TABLE {info.name} MATERIALIZE PROJECTION {name}"],
                    "engine_detail": {"projection": name, "order_by": list(pre), "columns": cols if not full else ["*"],
                                      "columns_share": round(min(len(cols) / n_cols, 1.0), 3), "full_copy": full,
                                      **({"needs_setting": "deduplicate_merge_projection_mode = 'rebuild'"} if info.deduplicating else {})}})
    return out


def _clause_text(sql: str, start_kw: str, ends: tuple[str, ...]) -> str | None:
    """The text of the outermost SELECT's clause starting at `start_kw`, up to the next of `ends` (top level only)."""
    from .apply.clickhouse import mask_nested
    masked = mask_nested(sql)
    m = re.search(rf"\b{start_kw}\b", masked, re.I)
    if not m:
        return None
    rest = masked[m.end():]
    stop = min([x.start() for e in ends if (x := re.search(rf"\b{e}\b", rest, re.I))] + [len(rest)])
    return sql[m.end():m.end() + stop].strip()


def _split(text: str) -> list[str]:
    from .discover.schema import _split_top
    return [p.strip() for p in _split_top(text or "") if p.strip()]


def _unalias(item: str) -> tuple[str, str | None]:
    m = re.match(r"^(.*?)\s+AS\s+[`\"]?(\w+)[`\"]?\s*$", item, re.I | re.S)
    return (m.group(1).strip(), m.group(2)) if m else (item.strip(), None)


def aggregating_candidates(info, uses: list[dict], cfg) -> list[dict]:
    """GROUP BY (a time bucket, a few dimensions) over one table, no FINAL, no join, every filter on a group key, every
    aggregate one a projection keeps: a projection that pre-aggregates, keyed by the same expressions. Load: measured
    statements must run often and read far more rows than they return; code statements are claimed with no load."""
    groups: dict[tuple, dict] = {}
    allowed = set(cfg["agg_functions"])
    for u in uses:
        sh = u["shape"]
        if not sh["aggregate"] or sh["final"] or sh["joined"] or sh["distinct"] or not sh["group_by"]:
            continue
        if not any(g.get("bucket") for g in sh["group_by"]):
            continue
        if not sh["aggregates"] or any(_agg_base(a["function"]) not in allowed for a in sh["aggregates"]):
            continue
        keys_raw = {g["column"] for g in sh["group_by"] if g.get("column") and not g.get("bucket")}
        bucketed = {g["column"] for g in sh["group_by"] if g.get("bucket")}
        # an equality filter's column becomes a key of the projection too (the engine aggregates its rows again);
        # a range on the raw column of a time bucket can not be evaluated on the projection's rows
        pinned = [f["column"] for f in sh["filters"] if f["op"] in ("eq", "in") and f["column"] not in keys_raw]
        raw_time = sorted({f["column"] for f in sh["filters"] if f["op"] == "range" and f["column"] in bucketed and f["column"] not in keys_raw})
        other = [f for f in sh["filters"] if f["column"] not in keys_raw and f["column"] not in pinned and f["column"] not in raw_time]
        if other:
            continue            # a filter on a column the projection does not keep: the engine cannot use it
        if len(keys_raw) + len(set(pinned)) > cfg["agg_max_dimensions"]:
            continue
        m = u.get("measured") or {}
        if m:
            rr, ret = float(m.get("rows_read_per_run") or 0), float(m.get("rows_returned_per_run") or 0)
            hours = float(m.get("window_hours") or 0)
            per_hour = int(m.get("executions") or 0) / hours if hours else None
            if rr / max(ret, 1.0) < cfg["agg_min_ratio"] or (per_hour is not None and per_hour < cfg["agg_min_runs_per_hour"]):
                continue
        elif not cfg["agg_static"]:
            continue
        text = _query_text(u)
        if text is None or re.search(r"\bARRAY\s+JOIN\b|\bJOIN\b", text, re.I):
            continue
        sel_items = [_unalias(x) for x in _split(_clause_text(text, "SELECT", ("FROM",)) or "")]
        grp_items = _split(_clause_text(text, "GROUP BY", ("HAVING", "ORDER BY", "LIMIT", "SETTINGS", "WITH", "FORMAT", "UNION")) or "")
        if sh.get("alias"):
            strip = re.compile(rf"(?<![\w.]){re.escape(sh['alias'])}\.")
            sel_items = [(strip.sub("", e), a) for e, a in sel_items]
            grp_items = [strip.sub("", g) for g in grp_items]
        alias = {a: e for e, a in sel_items if a}
        keys = [alias.get(g, g) for g in grp_items]
        aggs = [e for e, _ in sel_items if e not in keys and not any(e == alias.get(k) for k in grp_items)]
        if not keys or not aggs or any(re.search(r"\?|\{\w*\s*[:}]|%\(|__qp|«|\$\d|:\w+", x) for x in keys + aggs):
            continue
        keys = list(dict.fromkeys(sorted(set(pinned)) + keys))
        sig = (tuple(sorted(keys)), tuple(raw_time))
        g = groups.setdefault(sig, {"keys": keys, "aggs": [], "uses": [], "raw_time": raw_time})
        for a in aggs:
            if a not in g["aggs"]:
                g["aggs"].append(a)
        g["uses"].append(u)
    out = []
    for g in groups.values():
        name = f"{PREFIX}_agg_{_fp(info.name, *g['keys'])[:8]}"
        body = f"SELECT {', '.join(g['keys'])}, {', '.join(g['aggs'])} GROUP BY {', '.join(g['keys'])}"
        usable = not g["raw_time"]
        out.append({"kind": "aggregating_projection", "table": info.name, "uses": g["uses"],
                    "ddl": [f"ALTER TABLE {info.name} ADD PROJECTION {name} ({body})", f"ALTER TABLE {info.name} MATERIALIZE PROJECTION {name}"],
                    "engine_detail": {"projection": name, "group_by": g["keys"], "aggregates": g["aggs"], "usable": usable,
                                      **({} if usable else {"why_not_usable": "raw_time_range", "raw_time_columns": g["raw_time"],
                                                            "words": "the statements bound the raw time column, which the projection does not "
                                                                     "keep: the engine can not use it until the bound is on the bucket (a "
                                                                     "change to the statement, or a materialized view and a rewrite)"}),
                                      "sameness": "the statement does not change; the engine chooses the projection and its result is the engine's",
                                      **({"needs_setting": "deduplicate_merge_projection_mode = 'rebuild'"} if info.deduplicating else {})}})
    return out


def _agg_base(name: str) -> str:
    n = str(name or "").lower()
    while True:
        m = re.match(r"^(.+?)(if|ornull|orzero|ordefault|distinct)$", n)
        if not m:
            return n
        n = m.group(1)


def _query_text(u: dict) -> str | None:
    t = u.get("text") or ""
    if not t or Q.parse(t, ENGINE).holes:
        return None
    return re.sub(r"\?\s*\.\.", "?", t)


def rekey_candidate(info, uses: list[dict], create_sql: str, cfg) -> dict | None:
    """A new sorting key when the load-weighted majority of the table's statements want the same prefix. On a
    deduplicating engine the new key is a permutation of the old one (the same rows collapse); the partition key stays."""
    from .engines.clickhouse import plain_engine
    if not info.sorting_key or not uses:
        return None
    measured = any(u["weight"] for u in uses)
    if measured and sum(u["weight"] for u in uses) < cfg["rekey_min_read_bytes"]:
        return None             # a table read this little in the window does not pay for a copy of itself
    w = (lambda u: u["weight"]) if measured else (lambda u: 1)     # noqa: E731
    total = sum(w(u) for u in uses) or 1

    def share(key: list[str]) -> float:
        return sum(w(u) * served_fraction(u["shape"]["filters"], key) for u in uses) / total

    old = share(info.sorting_key)
    options = []
    for u in uses:
        f = u["shape"]["filters"]
        if not f or served_by(f, info.sorting_key):
            continue
        pre = wanted_prefix(f, info.sorting_key)
        if not pre or (info.deduplicating and not set(pre) <= set(info.sorting_key)):
            continue
        key = _rest_of_key(pre, info.sorting_key)
        if key != info.sorting_key and key not in options:
            options.append(key)
    if not options:
        return None
    best = max(options, key=lambda k: (share(k), -len(k)))
    new = share(best)
    if new < cfg["rekey_min_share"] or new - old < cfg["rekey_min_gain"]:
        return None
    gainers = [u for u in uses if served_fraction(u["shape"]["filters"], best) > served_fraction(u["shape"]["filters"], info.sorting_key)]
    if not measured and len({u["ref"] for u in gainers}) < cfg["rekey_min_statements_static"]:
        return None             # with no measured load, a few statements are no majority of anything
    m = Q.ENGINE_CLAUSE.search(plain_engine(create_sql or ""))
    if not m:
        return None
    copy = f"{info.name}__codecop_variant"
    part = f" PARTITION BY {info.partition_expr}" if info.partition_expr else ""
    served = [u for u in uses if served_fraction(u["shape"]["filters"], best) > served_fraction(u["shape"]["filters"], info.sorting_key)]
    return {"kind": "ordering_key", "table": info.name, "uses": served,
            "ddl": [f"CREATE TABLE {copy} AS {info.name} ENGINE = {m.group(1)}{part} ORDER BY ({', '.join(best)})",
                    f"INSERT INTO {copy} SELECT * FROM {info.name}"],
            "engine_detail": {"copy": copy, "old_key": list(info.sorting_key), "new_key": best, "served_share_old": round(old, 4),
                              "served_share_new": round(new, 4), "share_basis": "measured" if measured else "static (statements counted equally)",
                              "sandbox_engine": m.group(1), "dedup_identity_kept": set(best) == set(info.sorting_key)}}


# ---- FINAL / dedup on read --------------------------------------------------------------------------------------

def replacing_args(info) -> dict | None:
    """ReplacingMergeTree's version and is_deleted columns, from the definition; None for another engine."""
    from .engines.clickhouse import plain_engine
    m = re.search(r"ReplacingMergeTree\s*(?:\(([^)]*)\))?", plain_engine(info.create_sql or "") or info.engine or "", re.I)
    if not m or not re.search(r"Replacing", info.engine or "", re.I):
        return None
    args = [a.strip().strip("`\"") for a in (m.group(1) or "").split(",") if a.strip()]
    return {"version": args[0] if args else None, "is_deleted": args[1] if len(args) > 1 else None}


def partition_aligned(info) -> bool:
    """Every version of a sorting key is in one partition: the partition key is computed from sorting-key columns only
    (or there is one partition). Then FINAL merging each partition alone keeps the same rows."""
    if not info.partition_expr or info.partition_expr.strip().lower() in ("tuple()", ""):
        return True
    words = set(Q.WORD.findall(info.partition_expr))
    cols = {w for w in words if w in info.columns}
    return bool(cols) and cols <= set(info.sorting_key)


def _settings_added(sql: str, setting: str) -> str:
    body = sql.rstrip().rstrip(";")
    if re.search(r"\bSETTINGS\b(?![^(]*\))", body, re.I) and not re.search(r"\)\s*$", body):
        return f"{body}, {setting}"
    return f"{body} SETTINGS {setting}"


def _final_read(tree, info):
    return [r for r in Q.reads(tree) if r.table.lower() == info.name.lower() and r.final]


def dedup_rewrite_limit_by(sql: str, info, form: str = "limit_by") -> tuple[str, str] | None:
    """`t FINAL` replaced by the latest version of each row by the sorting key within its partition, which is what
    FINAL keeps on a ReplacingMergeTree(ver) with no is_deleted: LIMIT 1 BY key, _partition_id ordered by ver DESC, or
    argMax(col, ver) GROUP BY key, _partition_id. Sorting-key conjuncts (the same for every version) go inside."""
    args = replacing_args(info)
    if not args or not args["version"] or args["is_deleted"] or not info.sorting_key:
        return None
    p = Q.parse(sql, ENGINE)
    if not p.ok or p.holes:
        return None
    rds = _final_read(p.tree, info)
    if len(rds) != 1:
        return None
    rd = rds[0]
    single = sum(1 for r in Q.reads(p.tree) if r.select is rd.select) == 1
    used = set()
    for e_ in rd.select.iter_expressions():
        used |= Q.columns_in(e_, rd, info, single)
    if any(isinstance(e_, exp.Star) for e_ in rd.select.expressions):
        used |= set(info.columns)
    for j in rd.select.args.get("joins") or []:
        used |= Q.columns_in(j, rd, info, single)
    if single:
        named = set()
        for e_ in rd.select.iter_expressions():
            named |= Q.columns_in(e_, rd, None, True)
        aliases = {e_.alias for e_ in rd.select.expressions if isinstance(e_, exp.Alias)}
        if named - set(info.columns) - aliases - {"_partition_id", "_part"}:
            return None         # a column the definition does not show (added later by ALTER): the copy would lack it
    used = [c for c in info.columns if c in used]
    if not used:
        return None
    keys, _ = Q._key_conjuncts(rd, info, single, set(info.sorting_key))
    alias = rd.alias if rd.alias and rd.alias.lower() != rd.table.lower() else rd.table
    # the key conjuncts are copied as nodes (a parameter printed and parsed again would not survive), unqualified
    conds = []
    for k in keys:
        kk = k.copy()
        for c in kk.find_all(exp.Column):
            c.set("table", None)
        conds.append(kk)
    inner_where = " WHERE 1" if conds else ""
    key = ", ".join(info.sorting_key)
    ver = args["version"]
    if form == "limit_by":
        cols = ", ".join(dict.fromkeys(used + list(info.sorting_key)))
        inner = f"SELECT {cols} FROM {rd.table}{inner_where} ORDER BY {key}, {ver} DESC LIMIT 1 BY {key}, _partition_id"
    else:
        rest = [c for c in used if c not in info.sorting_key]
        if not rest:
            return None
        # one tuple per key: every column of the latest version together (no alias can shadow a column it reads)
        picked = ", ".join(f"codecop_latest.{i + 1} AS {c}" for i, c in enumerate(rest))
        inner = (f"SELECT {key}, {picked} FROM (SELECT {key}, argMax(tuple({', '.join(rest)}), {ver}) AS codecop_latest "
                 f"FROM {rd.table}{inner_where} GROUP BY {key}, _partition_id)")
    parsed = Q.parse(inner, ENGINE)
    if not parsed.ok:
        return None
    if conds:
        target = next((x for x in parsed.tree.find_all(exp.Select) if x.args.get("where") is not None), None)
        if target is None:
            return None
        target.set("where", exp.Where(this=Q._and(conds)))
    node = exp.Subquery(this=parsed.tree, alias=exp.TableAlias(this=exp.to_identifier(alias)))
    src = rd.node.parent if isinstance(rd.node.parent, exp.Final) else rd.node
    src.replace(node)
    try:
        out = p.tree.sql(dialect="clickhouse")
    except Exception:       # a tree sqlglot can not print back: no rewrite
        return None
    note = ("FINAL replaced by the latest version of each row: LIMIT 1 BY the sorting key and _partition_id, ordered by "
            f"{ver} descending") if form == "limit_by" else (f"FINAL replaced by argMax(column, {ver}) grouped by the sorting key "
                                                            "and _partition_id")
    return out, note


def push_into_final(sql: str, info) -> tuple[str, str] | None:
    """`SELECT ... FROM (SELECT ... FROM t FINAL ...) WHERE k = x`: an outer conjunct on a column the subquery passes
    through as a bare sorting-key column goes into the subquery's PREWHERE, before FINAL (the same for every version)."""
    p = Q.parse(sql, ENGINE)
    if not p.ok or p.holes:
        return None
    done = 0
    for rd in _final_read(p.tree, info):
        inner = rd.select
        sub = inner.parent
        if not isinstance(sub, exp.Subquery) or inner.args.get("group") or inner.args.get("limit") or inner.args.get("distinct") \
                or inner.find(exp.Window) or inner.args.get("joins") or inner.args.get("prewhere") is not None:
            continue
        outer = sub.find_ancestor(exp.Select)
        if outer is None or (outer.args.get("from") or outer.args.get("from_")) is None or outer.args.get("joins"):
            continue
        passthrough = {}
        for e_ in inner.expressions:
            target = e_.this if isinstance(e_, exp.Alias) else e_
            if isinstance(target, exp.Column) and target.name in info.sorting_key:
                passthrough[e_.alias_or_name] = target.name
        moved = []
        for c in Q.conjuncts(outer.args.get("where")):
            cols = list(c.find_all(exp.Column))
            if cols and all(x.name in passthrough for x in cols) and c.find(exp.Select) is None and not Q.has_hole(c):
                cc = c.copy()
                for x in cc.find_all(exp.Column):
                    x.replace(exp.column(passthrough[x.name]))
                moved.append(cc)
        if moved:
            inner.set("prewhere", exp.PreWhere(this=Q._and(moved)))
            done += 1
    if not done:
        return None
    return p.tree.sql(dialect="clickhouse"), "outer filters on sorting-key columns moved into the FINAL subquery's PREWHERE"


def drop_final(sql: str, info, cfg) -> tuple[str, str] | None:
    """FINAL removed where duplicates cannot change the result: every column the read uses is a sorting-key column,
    and the select is an aggregate of duplicate-insensitive functions or DISTINCT over them. No is_deleted (FINAL would
    drop deleted rows)."""
    args = replacing_args(info)
    if not args or args["is_deleted"]:
        return None
    p = Q.parse(sql, ENGINE)
    if not p.ok or p.holes:
        return None
    rds = _final_read(p.tree, info)
    if len(rds) != 1 or rds[0].joined or rds[0].select.args.get("joins"):
        return None
    rd = rds[0]
    sel = rd.select
    keyset = set(info.sorting_key)
    used = set()
    for e_ in sel.iter_expressions():
        used |= Q.columns_in(e_, rd, info, True)
    if not used or not used <= keyset or any(isinstance(e_, exp.Star) for e_ in sel.expressions):
        return None
    allowed = set(cfg["duplicate_insensitive"])
    aggs = []
    for e_ in sel.expressions:
        for f in e_.find_all(exp.AggFunc, exp.Anonymous, exp.Count, exp.Max, exp.Min):
            if f.find_ancestor(exp.Select) is sel:
                aggs.append(f)
    if aggs:
        for f in aggs:
            n = Q.fname(f, ENGINE)
            if isinstance(f, exp.Count) and isinstance(f.this, exp.Distinct):
                continue
            if n not in allowed:
                return None
        others = [e_ for e_ in sel.expressions if not list(e_.find_all(exp.AggFunc, exp.Anonymous, exp.Count, exp.Max, exp.Min))]
        group = {x.sql() for x in (sel.args.get("group").expressions if sel.args.get("group") else [])}
        if any(o.sql() not in group and (o.this.sql() if isinstance(o, exp.Alias) else o.sql()) not in group and
               not (isinstance(o, exp.Alias) and o.alias in {g for g in group}) for o in others):
            return None
    elif not (sel.args.get("distinct") or sel.args.get("group")):
        return None
    node = rd.node
    if isinstance(node.parent, exp.Final):
        node.parent.replace(node.copy())
    else:
        node.set("final", None)
    return p.tree.sql(dialect="clickhouse"), "FINAL dropped: only sorting-key columns are read, under DISTINCT or aggregates duplicates cannot change"


def final_candidates(info, uses: list[dict], cfg) -> list[dict]:
    args = replacing_args(info)
    if not cfg["final_rules"] or not args:
        return []
    out = []
    # the statements production ran (or that a candidate runs), heaviest first: each rule is one benchmark
    measured = any(u["weight"] for u in uses)
    picked = sorted([u for u in uses if u["shape"]["final"] and (u["weight"] or u.get("finding") or not measured)], key=lambda u: -u["weight"])
    for u in picked[:int(cfg["max_dedup_statements"])]:
        text = _query_text(u)
        if text is None:
            continue
        tries = []
        got = Q.prewhere_keys(text, ENGINE, info)
        if got:
            tries.append(("prewhere_keys", got))
        got = push_into_final(text, info)
        if got:
            tries.append(("filter_into_final", got))
        if partition_aligned(info) and info.partition_expr:
            tries.append(("per_partition_final", (_settings_added(text, "do_not_merge_across_partitions_select_final = 1"),
                                                  "FINAL merges each partition alone: the partition key is computed from sorting-key "
                                                  "columns, so every version of a row is in one partition")))
        for form in ("limit_by", "argmax"):
            got = dedup_rewrite_limit_by(text, info, form)
            if got:
                tries.append((form if form == "argmax" else "limit_1_by", got))
        got = drop_final(text, info, cfg)
        if got:
            tries.append(("drop_final", got))
        for rule, (sql, note) in tries:
            out.append({"kind": "dedup_on_read", "table": info.name, "uses": [u], "ddl": [], "rewrite_sql": sql,
                        "engine_detail": {"rule": rule, "note": note, "version_column": args["version"],
                                          "partition_aligned": partition_aligned(info)}})
    return out


# ---- the plan per table --------------------------------------------------------------------------------------------

def _definition(name: str, rank: dict | None, facts) -> str:
    for d in (rank or {}).get("table_definitions") or []:
        if _short(d["name"]).lower() == name.lower():
            return d.get("create_sql") or ""
    d = facts.definition(ENGINE, name) if facts else None
    return (d or {}).get("create_sql") or ""


def _version(rank: dict | None, facts) -> str:
    v = (rank or {}).get("engine_version") or ""
    if not v and facts:
        v = next((c.get("version") for c in (facts.catalog.get("connections") or {}).values() if c.get("engine") == ENGINE), "") or ""
    return str(v)


def detect(inventory: dict | None, facts=None, rank: dict | None = None, profile: dict | None = None, settings: dict | None = None,
           extra: list[dict] | None = None, previous: dict | None = None) -> dict:
    """advisor.json without measurements: per table its uses and its candidates as table suggestions. `previous`: the
    earlier document of the out dir, whose suggestion ids are kept (keep_ids)."""
    cfg = settings_of(settings)
    tables, uses = collect(inventory, facts, rank, extra)
    version = _version(rank, facts)
    plans, suggestions = [], []
    order = sorted(uses, key=lambda t: (-sum(u["weight"] for u in uses[t]), t))[:int(cfg["max_tables"])]
    for name in order:
        info = tables[name]
        us = uses[name]
        if not info.create_sql:
            info.create_sql = _definition(name, rank, facts)
        total = sum(u["weight"] for u in us)
        measured_any = total > 0
        cands = skip_index_candidates(info, us, profile, cfg, version, facts) + projection_candidates(info, us, cfg) + \
            aggregating_candidates(info, us, cfg)
        rk = rekey_candidate(info, us, info.create_sql or _definition(name, rank, facts), cfg)
        if rk:
            cands.append(rk)
        cands += final_candidates(info, us, cfg)

        def served_weight(c):
            return sum(u["weight"] for u in c["uses"]) if measured_any else len(c["uses"])
        table_level = sorted([c for c in cands if c["kind"] in TABLE_KINDS], key=lambda c: (-served_weight(c), KINDS.index(c["kind"])))
        kept = table_level[:int(cfg["max_candidates_per_table"])]
        dropped = len(table_level) - len(kept)
        kept += [c for c in cands if c["kind"] == "dedup_on_read"]
        for c in kept:
            sid = _fp(c["kind"], name, *c["ddl"], c.get("rewrite_sql") or "")
            serves = [_serves(u, total, measured_any) for u in c["uses"]]
            weight = sum(u["weight"] for u in c["uses"])
            suggestions.append({
                "id": None, "fingerprint": sid, "engine": ENGINE, "kind": c["kind"], "table": name, "ddl": c["ddl"],
                "serves": serves, "read_gain": {"basis": "claimed", "load_share": round(weight / total, 6) if total else None,
                                                "load_share_basis": "measured" if measured_any else "static",
                                                "statements": len(serves)},
                "write_cost": {"measured": False, "reason": "bench_not_run"} if c["kind"] in TABLE_KINDS else None,
                "size": None, "verdict": "claimed", "basis": "rule",
                "engine_detail": {**c["engine_detail"], **({"rewrite_sql": c["rewrite_sql"]} if c.get("rewrite_sql") else {}),
                                  **({"trials": c["trials"]} if c.get("trials") else {})},
                "outcome": None})
        plans.append({
            "table": name, "engine": info.engine, "source": info.source, "rows": info.rows, "sorting_key": info.sorting_key,
            "partition_key": info.partition_expr, "skip_indexes": [{k: i.get(k) for k in ("name", "type", "expr", "granularity")} for i in info.skip_indexes],
            "projections": [{"name": p.get("name")} for p in info.projections], "read_bytes": total, "load_basis": "measured" if measured_any else "static",
            "statements": [{"ref": u["ref"], "finding": u.get("finding"), "sql_from": u["sql_from"], "located": u["located"], "file": u.get("file"),
                            "line": u.get("line"), "weight": u["weight"], "measured": u["measured"], "dynamic": u["dynamic"],
                            **({"time_window_hours": w} if (w := window_hours(u.get("text") or "")) else {}),
                            **({"production_facts": u["production_facts"]} if u["production_facts"] else {}),
                            "filters": [{k: f[k] for k in ("column", "op", "expr") if f.get(k)} for f in u["shape"]["filters"]],
                            "group_by": u["shape"]["group_by"], "order_by": u["shape"]["order_by"], "final": u["shape"]["final"],
                            "columns": len(u["shape"]["columns"]), "key_used": sorted(key_service(u["shape"]["filters"], info.sorting_key)),
                            "wanted_prefix": wanted_prefix(u["shape"]["filters"], info.sorting_key)} for u in us],
            "candidates_dropped_over_cap": dropped})
    suggestions.sort(key=lambda s: (-(s["read_gain"]["load_share"] or 0), KINDS.index(s["kind"]), s["table"], s["fingerprint"]))
    registry = keep_ids(suggestions, previous)
    attach_production(suggestions, facts, cfg, plans)
    return {"schema_version": SCHEMA_VERSION, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "engine": ENGINE,
            "engine_version": version, "settings": cfg, "tables": plans, "table_suggestions": suggestions, "summary": summarize(plans, suggestions),
            "id_registry": registry}


def keep_ids(suggestions: list[dict], previous: dict | None) -> dict:
    """Each suggestion's id (TS-001...), kept across `codecop advise` runs in the same out dir: a suggestion whose
    fingerprint (its kind, table, DDL and rewrite) an earlier document gave an id keeps it; a new one gets the next
    number never given. Ids were positions in the load order, so a pull that added statements renumbered every
    suggestion and the ids a locality pull printed named other suggestions after it. Results join by fingerprint either
    way (db_locality.json, bench records). Returns the registry (fingerprint -> id) that advisor.json keeps."""
    reg: dict[str, str] = {}
    for fp, sid in ((previous or {}).get("id_registry") or {}).items():
        if isinstance(fp, str) and isinstance(sid, str):
            reg[fp] = sid
    for s in (previous or {}).get("table_suggestions") or []:
        if s.get("fingerprint") and s.get("id"):
            reg.setdefault(s["fingerprint"], s["id"])
    taken = {sid for sid in reg.values()}
    n = max((int(m.group(1)) for sid in taken if (m := re.fullmatch(r"TS-(\d+)", sid))), default=0)
    for s in suggestions:
        if s["fingerprint"] in reg:
            s["id"] = reg[s["fingerprint"]]
            continue
        n += 1
        s["id"] = reg[s["fingerprint"]] = f"TS-{n:03d}"
    return reg


def summarize(plans: list[dict], suggestions: list[dict]) -> dict:
    by_kind = {k: sum(1 for s in suggestions if s["kind"] == k) for k in KINDS}
    verdicts: dict[str, int] = defaultdict(int)
    states: dict[str, int] = defaultdict(int)
    for s in suggestions:
        verdicts[s["verdict"]] += 1
        if s.get("outcome"):
            states[s["outcome"]["state"]] += 1
    return {"tables": len(plans), "statements": sum(len(p["statements"]) for p in plans), "suggestions": len(suggestions),
            "by_kind": by_kind, "by_verdict": dict(verdicts), "states": dict(states)}


# ---- the statements the benchmark runs --------------------------------------------------------------------------

def bind(doc: dict, inventory: dict | None, facts, rank: dict | None, extra: list[dict] | None, dynamic: dict | None = None,
         previous: dict | None = None, settings: dict | None = None) -> dict:
    """Every measured statement of a planned table that no ranked, observed or scenario candidate runs gets a runnable
    form built from production's text (scenario_bind.runnable: the observed stage's fill, gate and values), `AB-001`...
    Its id is kept across runs (`previous`). Fills `finding` on the statements and on `serves[]`. `doc["runnable"]`."""
    from . import scenario_bind
    from .observed import settings_of as dyn_settings
    cfg = settings_of(settings or doc.get("settings"))
    ids = {str((r.get("observed") or {}).get("hash")): r["finding"] for r in (previous or {}).get("runnable") or []}
    used = set(ids.values()) | {c.get("finding") for c in list((rank or {}).get("candidates") or []) + list(extra or [])}
    built, failed = {}, {}
    wanted = {sv["statement"] for s in doc["table_suggestions"] for sv in s["serves"]}
    n = 0
    dyn = dyn_settings(dynamic)
    for plan in sorted(doc["tables"], key=lambda p: -p["read_bytes"]):
        if not facts or not any(s["table"] == plan["table"] for s in doc["table_suggestions"]):
            continue
        for st in sorted(plan["statements"], key=lambda s: -s["weight"]):
            if st.get("finding") or st["sql_from"] != "query_log":
                continue
            h = st["ref"].split(":", 1)[1]
            if h in built:
                st["finding"] = built[h]["finding"]
                continue
            if h in failed or len(built) >= int(cfg["max_runnable"]) or (st["ref"] not in wanted and not st["weight"]):
                if h in failed:
                    st["why_not_runnable"] = failed[h]
                continue
            finding = ids.get(h)
            if finding is None:
                n += 1
                while f"AB-{n:03d}" in used:
                    n += 1
                finding = f"AB-{n:03d}"
            used.add(finding)
            cand, why = scenario_bind.runnable({"hash": h, "site_ids": st.get("site_ids") or [], "located": st["located"]},
                                               facts, inventory, ENGINE, finding, dyn)
            if cand is None:
                failed[h] = why
                st["why_not_runnable"] = why
                continue
            cand["built_for"] = "advisor"
            cand["title"] = cand["title"].replace("(built for a scenario)", "(built for the access-path advisor)")
            built[h] = cand
            st["finding"] = finding
    findings_of = {p["table"]: {st["ref"]: st.get("finding") for st in p["statements"]} for p in doc["tables"]}
    for s in doc["table_suggestions"]:
        for sv in s["serves"]:
            sv["finding"] = findings_of.get(s["table"], {}).get(sv["statement"]) or sv.get("finding")
    doc["runnable"] = list(built.values())
    doc["summary"]["runnable_built"] = len(built)
    reasons: dict[str, int] = defaultdict(int)
    for x in failed.values():
        reasons[x] += 1
    doc["summary"]["not_runnable"] = dict(reasons)
    return doc


# ---- proof on the sandbox ---------------------------------------------------------------------------------------

def _nums(m) -> dict:
    return {"ok": m.ok, **{k: getattr(m, k) for k in ("read_rows", "read_bytes", "result_rows", "selected_parts", "selected_marks",
                                                       "duration_ms", "memory_bytes")}, **({"error": m.error[:300]} if m.error else {})}


def projections_used(sb, sql: str, params: dict) -> list[str] | None:
    """The projections the server chose for one run of the statement (system.query_log.projections)."""
    import uuid
    from .engines.base import QueryError
    qid = f"codecop-adv-{uuid.uuid4().hex[:12]}"
    try:
        sb._http(sb.frozen(sql.strip().rstrip(";")) + " FORMAT Null", params,
                 {"query_id": qid, "log_queries": 1, "use_query_cache": 0, **getattr(sb, "query_limits", {})})
        sb._http("SYSTEM FLUSH LOGS")
        rows = sb.rows("SELECT projections FROM system.query_log WHERE type = 'QueryFinish' AND query_id = {q:String}", {"q": qid})
    except QueryError:
        return None
    return [str(p).split(".")[-1] for p in (rows[0].get("projections") or [])] if rows else None


def _params(cand: dict, profile: dict) -> tuple[dict, dict | None]:
    from . import fidelity
    typical = fidelity.params_of(cand, profile)
    heavy = ((profile or {}).get("param_overrides") or {}).get(cand["finding"] + fidelity.HEAVY)
    return typical, ({**typical, **heavy} if heavy else None)


def _judge(sb, base, var, variant: dict, pending: dict, compare) -> tuple[str, str, bool | None, str]:
    from . import bench as B
    match, compared = compare.settle(variant, var, pending)
    why = compared.removeprefix("not compared: ") if match is None else ""
    v, r = B.verdict(base, var, True, compare.rows_only, sb.floor_bytes, sb.floor_rows, match=match, why=why)
    return v, r, (match if var.ok else None), compared


def measure_statements(sb, stmts: list[dict], cands: dict, runs: int, sql_for, setup: list[str] | None, base: dict,
                       check_projection: str | None = None, check_index: str | None = None, serving: set | None = None):
    """Every statement in `stmts` measured with the candidate in place (the caller applies and undoes its setup around
    this call; a rewrite has none): the typical run, the heavy run when there is one. Returns (records, pending): the
    comparisons are settled by `settle_all` once the setup is undone (bench.Comparison's two steps)."""
    from . import bench as B
    out, later = [], []
    for st in stmts:
        cand = cands[st["finding"]]
        b = base.get(st["finding"])
        if b is None or not b["typical"].ok:
            continue
        serves = st["ref"] in (serving or set())
        rec = {"finding": st["finding"], "statement": st["ref"], "serves": serves, "weight": st["weight"]}
        sql = sql_for(cand)
        if not sql:
            out.append({**rec, "skipped": "rule_not_applicable_to_runnable_form"})
            continue
        variant = {"sql": sql, "same_results": True, "setup_sql": setup or []}
        tm = sb.measure(sql, b["params"], runs if serves else 1)
        cmp_t = B.Comparison(sb, cand, b["typical"], b["params"])
        pend_t = cmp_t.with_setup(variant, tm)
        hm = cmp_h = pend_h = None
        if b.get("heavy") is not None and b["heavy"].ok:
            hm = sb.measure(sql, b["heavy_params"], 1)
            cmp_h = B.Comparison(sb, cand, b["heavy"], b["heavy_params"])
            pend_h = cmp_h.with_setup(variant, hm)
        if check_projection and serves:
            used = projections_used(sb, sql, b["params"])
            rec["engine_used"] = None if used is None else check_projection in used
            rec["projections_used"] = used
        if check_index and serves and tm.ok:
            rec["engine_used"] = check_index in (tm.explain or "")
        later.append((rec, b, tm, variant, pend_t, cmp_t, hm, pend_h, cmp_h))
        out.append(rec)
    return out, later


def settle_all(sb, later: list) -> None:
    from . import bench as B
    for rec, b, tm, variant, pend_t, cmp_t, hm, pend_h, cmp_h in later:
        tv, tr, tmatch, tcmp = _judge(sb, b["typical"], tm, variant, pend_t, cmp_t)
        rec["typical"] = {"before": _nums(b["typical"]), "after": _nums(tm), "verdict": tv, "reason": tr, "results_match": tmatch, "compared": tcmp}
        if hm is not None:
            hv, hr, hmatch, hcmp = _judge(sb, b["heavy"], hm, variant, pend_h, cmp_h)
            if b["typical"].result_rows == 0 and hmatch is True and tmatch is not False and tm.ok:
                # the typical run returns nothing, as production's does: its sameness is shown on the heavy run
                tv, tr = B.verdict(b["typical"], tm, True, cmp_t.rows_only, sb.floor_bytes, sb.floor_rows, match=True, empty_shown=True)
                rec["typical"].update(verdict=tv, reason=tr)
            rec["heavy"] = {"before": _nums(b["heavy"]), "after": _nums(hm), "verdict": hv, "reason": hr, "results_match": hmatch, "compared": hcmp}
            rec["verdict"], rec["reason"] = B.combined_verdict((tv, tr), (hv, hr))
        else:
            rec["verdict"], rec["reason"] = tv, tr
        rec["results_match"] = False if False in (tmatch, (rec.get("heavy") or {}).get("results_match")) else tmatch


def _variant_sql(s: dict):
    if s["kind"] == "ordering_key":
        copy = s["engine_detail"]["copy"]
        return lambda cand: Q.rename_table(cand["baseline_sql"], ENGINE, s["table"], copy)
    return lambda cand: cand["baseline_sql"]


def _rewrite_sql(s: dict, info):
    """The rule applied to the runnable statement (its baseline, values in place of `?`)."""
    rule = s["engine_detail"]["rule"]

    def make(cand):
        sql = cand["baseline_sql"]
        if rule == "prewhere_keys":
            got = Q.prewhere_keys(sql, ENGINE, info)
        elif rule == "filter_into_final":
            got = push_into_final(sql, info)
        elif rule == "per_partition_final":
            got = (_settings_added(sql, "do_not_merge_across_partitions_select_final = 1"), "") \
                if partition_aligned(info) and re.search(r"\bFINAL\b", sql, re.I) else None
        elif rule in ("limit_1_by", "argmax"):
            got = dedup_rewrite_limit_by(sql, info, "limit_by" if rule == "limit_1_by" else "argmax")
        elif rule == "drop_final":
            got = drop_final(sql, info, settings_of(None))
        else:
            got = None
        return got[0] if got else None
    return make


def table_info(name: str, rank: dict | None, facts, inventory: dict | None = None) -> "Q.TableInfo | None":
    tables = Q.tables_from_inventory(inventory or {})
    if facts:
        tables.update(Q.tables_from_catalog(facts, ENGINE))
    info = tables.get(name)
    if info is not None and not info.create_sql:
        info.create_sql = _definition(name, rank, facts)
    return info


def prove_table(sb, doc: dict, plan: dict, suggestions: list[dict], stmts: list[dict], cands: dict, profile: dict, runs: int,
                bench_settings: dict | None, insert_side: bool, info, log=lambda msg: None) -> list[dict]:
    """Every suggestion of one table, as a set: built once, every runnable statement of the table measured with it."""
    import time
    from . import writecost
    from .engines.base import QueryError, SandboxError
    base = {}
    for st in stmts:
        c = cands[st["finding"]]
        p, hp = _params(c, profile)
        t = sb.measure(c["baseline_sql"], p, runs)
        h = sb.measure(c["baseline_sql"], hp, 1) if hp and t.ok else None
        base[st["finding"]] = {"typical": t, "heavy": h, "params": p, "heavy_params": hp}
    out = []
    cfg = settings_of(doc.get("settings"))
    for s in suggestions:
        served = {sv["statement"] for sv in s["serves"]}
        rec = {"fingerprint": s["fingerprint"], "id": s["id"], "kind": s["kind"], "table": s["table"], "statements": []}
        ddl = s["ddl"]
        detail = s.get("engine_detail") or {}
        if not any(st["ref"] in served for st in stmts) and (detail.get("production") or {}).get("status") != "answered" \
                and (detail.get("production_trial") or {}).get("status") != "answered":
            # no runnable statement it serves: judged "claimed, not measured" whatever the other statements read with it,
            # so it is not built (building one on a table of many parts took most of a first look)
            out.append({**rec, "skip": "no_runnable_statement"})
            log(f"advisor {s['id']} {s['kind']} on {s['table']}: not built (no runnable statement it serves)")
            continue
        try:
            if s["kind"] == "dedup_on_read":
                mine = [st for st in stmts if st["ref"] in served]
                got, later = measure_statements(sb, mine, cands, runs, _rewrite_sql(s, info), None, base, serving=served)
                settle_all(sb, later)
                rec["statements"] = got
                out.append(rec)
                log(f"advisor {s['id']} {s['kind']} ({s['engine_detail']['rule']}) on {s['table']}: " + "; ".join(
                    f"{x['finding']} {x.get('verdict') or x.get('skipped')}" for x in got))
                continue
            trials = s["engine_detail"].get("trials") or [{"ddl": s["ddl"]}]
            chosen = trials[0]
            if len(trials) > 1:
                rec["trials"] = []
                mine = [st for st in stmts if st["ref"] in served]
                best = None
                for tr in trials:
                    try:
                        sb.apply_setup(tr["ddl"])
                        got, later = measure_statements(sb, mine, cands, 1, _variant_sql(s), tr["ddl"], base, serving=served)
                    finally:
                        sb.undo_setup(tr["ddl"])
                    settle_all(sb, later)
                    ratio = _weighted([x for x in got if x.get("typical")], "typical")
                    rec["trials"].append({"granularity": tr.get("granularity"), "read_ratio": None if ratio is None else round(ratio, 4)})
                    # the smallest read wins; at an equal read the coarser index (the later trial) is smaller to keep
                    if ratio is not None and (best is None or ratio <= best[0] + 1e-9):
                        best = (ratio, tr)
                chosen = best[1] if best else trials[0]
                rec["granularity"] = chosen.get("granularity")
            ddl = chosen["ddl"]
            before = sb.storage_bytes([s["table"]], [])
            started = time.monotonic()
            notes = sb.apply_setup(ddl)
            rec["setup_s"] = round(time.monotonic() - started, 1)
            if notes:
                rec["setup_notes"] = notes
            rec["storage_delta_bytes"] = sb.storage_bytes([s["table"]], ddl) - before
            rec["table_bytes"] = before
            try:
                got, later = measure_statements(sb, stmts, cands, runs, _variant_sql(s), ddl, base,
                                                check_projection=s["engine_detail"].get("projection"),
                                                check_index=s["engine_detail"].get("index"), serving=served)
            finally:
                sb.undo_setup(ddl)
            settle_all(sb, later)
            rec["statements"] = got
            rec["ddl"] = ddl
            scaled = sb._granularity_of(s["table"]) if hasattr(sb, "_granularity_of") else None
            if scaled:
                rec["granularity"] = scaled
            on_marks = bool(scaled) and s["kind"] in KEY_ORDER_KINDS
            gain = _weighted([x for x in got if x["serves"] and x.get("typical")], "typical", "selected_marks" if on_marks else "read_bytes")
            prod = (s.get("engine_detail") or {}).get("production") or {}
            # a skip index the sandbox can not judge (where its values sit) but production's counts say reads less: its
            # insert side is still the sandbox's to measure
            prod_gain = s["kind"] == "skip_index" and prod.get("status") == "answered" and prod.get("ratio") is not None \
                and prod["ratio"] <= 1 - float(cfg["min_read_gain"]) and (prod.get("floor") is None or prod["floor"] <= 1 - float(cfg["min_read_gain"]))
            if insert_side and ((gain is not None and gain <= 1 - float(cfg["min_read_gain"])) or prod_gain):
                rec["insert_cost"] = writecost.measure(sb, s["table"], ddl, bench_settings or {}, log)
            log(f"advisor {s['id']} {s['kind']} on {s['table']}: weighted read x{'-' if gain is None else round(gain, 3)} over "
                f"{sum(1 for x in got if x['serves'])} served statement(s), {sum(1 for x in got if not x['serves'])} other(s) measured")
        except QueryError as e:
            rec["setup_error"] = str(e)[:400]
            sb.undo_setup(ddl)
            try:        # a failed MATERIALIZE stays queued and fails every later mutation of the table: removed
                sb.execute("KILL MUTATION WHERE database = {d:String} AND table = {t:String} SYNC", sb._where(s["table"]))
            except QueryError:
                pass
            log(f"advisor {s['id']} {s['kind']} on {s['table']}: setup failed: {str(e)[:200]}")
        except SandboxError as e:
            why = sb.revive() if hasattr(sb, "revive") else ""
            rec["setup_error"] = f"the sandbox server stopped ({why or e})"[:400]
            log(f"advisor {s['id']} {s['kind']} on {s['table']}: the sandbox stopped ({why or e})")
        out.append(rec)
    return out


def _weighted(rows: list[dict], run: str, field: str = "read_bytes") -> float | None:
    """The load-weighted read ratio (`field` after / before: bytes, or selected marks for a re-key or projection on a
    sandbox whose granules are scaled to production's) over measured statements; equal weights when none has a load."""
    rows = [r for r in rows if ((r.get(run) or {}).get("after") or {}).get("ok") and (r[run]["before"].get(field) or 0) > 0]
    if not rows:
        return None
    ws = [r["weight"] for r in rows]
    if not any(ws):
        ws = [1] * len(rows)
    return sum(w * (r[run]["after"].get(field) or 0) / r[run]["before"][field] for w, r in zip(ws, rows)) / sum(ws)


def hook(doc: dict, rank_data: dict, runs: int, bench_settings: dict | None, scales: tuple, rank: dict | None = None, facts=None,
         inventory: dict | None = None, log=lambda msg: None, on_record=None):
    """(the bench hook, the results by scale). bench.run calls the hook for each load group while its tables are loaded;
    each planned table is proved once per scale, in the call where it and its runnable statements are loaded.
    `on_record(results)` is called after each table, so a caller can keep the records written while the bench runs."""
    results: dict[float, list[dict]] = {}
    cands = {c["finding"]: c for c in rank_data.get("candidates") or []}
    done: dict[float, set] = {}
    last = max(scales) if scales else None
    infos: dict[str, object] = {}

    def run(sb, tables, profile, fraction, findings=None):
        loaded = {_short(t["name"]).lower() for t in tables if t.get("ok")}
        # the advisor plans by the bare table name; the sandbox holds a database-qualified one (`app.runs`) in
        # its own database, so the DDL is sent for that name
        full = {_short(t["name"]).lower(): t["name"] for t in tables if t.get("ok")}
        seen = done.setdefault(fraction, set())
        for plan in doc["tables"]:
            name = plan["table"]
            if name in seen or name.lower() not in loaded:
                continue
            sugg = [s for s in doc["table_suggestions"] if s["table"] == name]
            if not sugg:
                continue
            stmts = [st for st in plan["statements"] if st.get("finding") in cands and (findings is None or st["finding"] in findings)
                     and all(_short(t).lower() in loaded for t in cands[st["finding"]].get("tables") or [])]
            # one finding runs one statement: several uses of it (one per read of the table) are measured once
            stmts = list({st["finding"]: st for st in sorted(stmts, key=lambda x: x["weight"])}.values())
            stmts = sorted(stmts, key=lambda x: -x["weight"])[:int(settings_of(doc.get("settings"))["max_statements_per_table"])]
            seen.add(name)
            if not stmts:
                results.setdefault(fraction, []).extend({"fingerprint": s["fingerprint"], "id": s["id"], "kind": s["kind"], "table": name,
                                                         "statements": [], "skip": "no_runnable_statement"} for s in sugg)
                continue
            if name not in infos:
                infos[name] = table_info(name, rank or rank_data, facts, inventory)
            log(f"advisor: {name}: {len(sugg)} candidate(s) over {len(stmts)} runnable statement(s)")
            where = full.get(name.lower(), name)
            got = prove_table(sb, doc, plan, [qualified(s, where) for s in sugg], stmts, cands, profile, runs, bench_settings,
                              fraction == last, infos[name], log)
            for rec in got:
                rec["table"] = name
            results.setdefault(fraction, []).extend(got)
            if on_record is not None:
                on_record(results)
        return None
    return run, results


def qualified(s: dict, where: str) -> dict:
    """The suggestion with its DDL sent to `where`, the name the sandbox holds the table under (database-qualified
    when the definition is): `ALTER TABLE runs ...` becomes `ALTER TABLE app.runs ...`. A suggestion that
    copies the table (ordering_key) is left as planned."""
    import copy
    from .engines.clickhouse import quote_table
    if where == s["table"] or s["kind"] == "ordering_key":
        return s
    lead = re.compile(rf"^(\s*ALTER\s+TABLE\s+)[`\"]?{re.escape(s['table'])}[`\"]?(?=\s)", re.I)

    def move(ddl: list[str]) -> list[str]:
        return [lead.sub(lambda m: m.group(1) + quote_table(where), d) for d in ddl]
    out = copy.deepcopy(s)
    out["table"] = where
    out["ddl"] = move(out.get("ddl") or [])
    for tr in (out.get("engine_detail") or {}).get("trials") or []:
        tr["ddl"] = move(tr.get("ddl") or [])
    return out


def chain(*hooks):
    """One bench hook from several: each is called; the first one's result is the scale's `groups`."""
    live = [h for h in hooks if h is not None]
    if not live:
        return None

    def run(sb, tables, profile, fraction, findings=None):
        first = None
        for i, h in enumerate(live):
            got = h(sb, tables, profile, fraction, findings=findings)
            if i == 0:
                first = got
        return first
    return run


def bench_record(results: dict[float, list[dict]]) -> dict:
    """What bench.json keeps under `advisor`: per scale, each suggestion's proof record."""
    return {"schema_version": SCHEMA_VERSION, "scales": [{"fraction": f, "results": rs} for f, rs in sorted(results.items())]}


# ---- outcomes ------------------------------------------------------------------------------------------------

WORDS = {
    "verified": "reads less on the statements it serves, the same rows, within the insert-cost thresholds",
    "fix_costs_inserts": "reads less, but costs inserts above the thresholds: a trade-off",
    "fix_results_differ": "a statement returned other rows with it",
    "regresses_other_statements": "another statement of the table reads more with it",
    "no_variant_reads_less": "measured: the statements it serves read no less",
    "engine_did_not_use_it": "the server did not choose the projection for the statements it was built for",
    "skip_index_locality_unknown": "could not be judged on generated data: where the column's values sit in production is not known",
    "claimed_not_measured": "no statement it serves has a runnable form: claimed, not measured",
    "insert_cost_not_measured": "reads less, but its insert side could not be measured",
    "sandbox_could_not_run": "the sandbox could not build it",
    "bench_not_run": "not benchmarked yet",
    "a_projection_serves_it": "a projection with the same order serves the same statements, for less",
    "already_cheap_measured": "the statements it serves already read little",
    "not_usable_as_written": "the statements bound a column the projection does not keep: the engine can not use it",
    "parameters_match_no_rows": "the statements it serves read nothing on the sandbox: their values match no rows there",
    "insert_cost_near_limit": "reads less; insert cost near the limit: the measured spread of the insert time crosses it (a trade-off)",
    # counted on production by aggregates (realdb/locality.py): the read side of an index that is not built
    "measured_on_production": "Read side measured on production (simulated), insert side verified",
    "production_floor": "counted on production: the statements already read only granules that hold their rows",
    "production_counts_disagree": "could not be judged: the sandbox's marks and production's row counts disagree",
    "table_too_small": "nothing to gain: the table is read whole in a few granules (counted on production's catalog, no statement sent)",
}
# How the four states take these: a skip index whose read side was counted on production
# (measured_on_production) and whose insert side the sandbox measured within the limits is judged, but never fixed:
# "blocked" (shown as "Problem found, no fix yet") with its own reason, until `codecop apply --trial` evidence or a sandbox proof
# on faithful data. Its insert side over a limit is the usual trade-off; not measured, insert_cost_not_measured.
STATE_OF = {"measured_on_production": "blocked", "production_floor": "nothing_to_gain", "production_counts_disagree": "not_judged",
            "table_too_small": "nothing_to_gain",
            "verified": "fixed", "fix_costs_inserts": "blocked", "fix_results_differ": "blocked", "regresses_other_statements": "blocked",
            "no_variant_reads_less": "blocked", "engine_did_not_use_it": "blocked", "skip_index_locality_unknown": "not_judged",
            "claimed_not_measured": "not_judged", "insert_cost_not_measured": "not_judged", "sandbox_could_not_run": "not_judged",
            "bench_not_run": "not_judged", "a_projection_serves_it": "nothing_to_gain", "already_cheap_measured": "nothing_to_gain",
            "not_usable_as_written": "not_judged", "parameters_match_no_rows": "not_judged", "insert_cost_near_limit": "blocked"}
VERDICT_OF = {"measured_on_production": "measured_on_production", "production_floor": "no_change", "table_too_small": "no_change",
              "production_counts_disagree": "evidence_only", "verified": "verified", "fix_costs_inserts": "trade_off", "fix_results_differ": "results_differ",
              "regresses_other_statements": "regresses", "no_variant_reads_less": "no_change", "engine_did_not_use_it": "not_used",
              "skip_index_locality_unknown": "evidence_only", "claimed_not_measured": "claimed", "insert_cost_not_measured": "not_measured",
              "sandbox_could_not_run": "failed", "bench_not_run": "claimed", "a_projection_serves_it": "superseded",
              "already_cheap_measured": "no_change", "not_usable_as_written": "evidence_only", "parameters_match_no_rows": "not_measured",
              "insert_cost_near_limit": "trade_off"}


def _outcome(reason: str, **evidence) -> dict:
    return {"state": STATE_OF[reason], "reason": reason, "words": WORDS[reason], **({"evidence": evidence} if evidence else {})}


def _production_evidence(prod: dict) -> dict:
    """What a production count adds to an outcome's evidence: numbers and codes only."""
    return {"basis": "production_simulation", "production": {k: prod[k] for k in (
        "statement_id", "ratio", "spread", "floor", "before", "after", "probes", "by_rank", "thresholds", "window_hours", "window_basis",
        "granule_basis", "estimate", "counted_over", "cost") if prod.get(k) is not None}}


def judge(s: dict, rec: dict | None, cfg: dict, insert_cfg: dict) -> dict:
    """One suggestion's outcome from its proof record, in the four states (blockers.STATES), and from production's counts
    when `codecop db pull --locality` made them (engine_detail.production)."""
    out = _judge_sandbox(s, rec, cfg, insert_cfg)
    prod = (s.get("engine_detail") or {}).get("production") or {}
    if prod.get("status") == "nothing_to_gain" and out["state"] == "not_judged":
        # its table is too small for any index or key to matter (locality.too_small): no statement was spent on it
        return _outcome("table_too_small", basis="production_catalog", production={k: prod[k] for k in ("status", "reason") if prod.get(k)})
    if prod and out["reason"] in ("skip_index_locality_unknown", "bench_not_run", "claimed_not_measured") and "production" not in (out.get("evidence") or {}):
        # not counted on production, or counted to its floor only: why (a refusal, the budget, a LIKE, minmax on equality)
        out.setdefault("evidence", {})["production"] = {k: prod[k] for k in ("status", "reason", "floor", "basis") if prod.get(k) is not None}
    return out


def _skip_index_on_production(s: dict, rec: dict | None, cfg: dict, insert_cfg: dict, prod: dict) -> dict | None:
    """A skip index the sandbox can not judge, counted on production: production's floor or ratio decide the read side;
    the sandbox still proves the DDL builds, the rows are the same and what inserts cost. Never `fixed` by itself."""
    pev = _production_evidence(prod)
    gain = 1 - float(cfg["min_read_gain"])
    if prod.get("floor") is not None and prod["floor"] > gain:
        return _outcome("production_floor", **pev)
    if prod.get("ratio") is None:
        return None             # the floor leaves room and this index type is not simulated: the sandbox's rule stands
    if prod["ratio"] > gain:
        return _outcome("no_variant_reads_less", **pev)
    if rec is None or rec.get("skip") == "no_runnable_statement":
        return _outcome("bench_not_run" if rec is None else "insert_cost_not_measured", **pev,
                        insert_cost={"measured": False, "reason": "bench_not_run" if rec is None else "no_runnable_statement"})
    if rec.get("setup_error"):
        from .blockers import error_class
        return _outcome("sandbox_could_not_run", error=error_class(rec["setup_error"]), **pev)
    if any(r.get("results_match") is False for r in rec.get("statements") or []):
        return _outcome("fix_results_differ", statements=[r["finding"] for r in rec["statements"] if r.get("results_match") is False], **pev)
    ic = rec.get("insert_cost")
    if not ic or not ic.get("measured"):
        return _outcome("insert_cost_not_measured", **pev, insert_cost={k: (ic or {}).get(k) for k in ("measured", "reason")})
    from .writecost import near_limit, within
    if within(ic, insert_cfg) is False:
        return _outcome("insert_cost_near_limit" if near_limit(ic, insert_cfg) else "fix_costs_inserts", **pev, trade_off=True,
                        insert_cost={k: ic.get(k) for k in ("insert_time_ratio", "insert_time_ratio_range", "storage_ratio", "parts_ratio") if k in ic})
    return _outcome("measured_on_production", **pev,
                    insert_cost={k: ic.get(k) for k in ("insert_time_ratio", "insert_time_ratio_range", "storage_ratio", "parts_ratio") if k in ic})


VERIFIED_WHERE = {"same_rows": "sandbox: the served statements returned the same rows with the change",
                  "engine_used": "sandbox: the server chose the projection (projections only)",
                  "read_reduction": "production: granules counted by aggregates over production's own parts (nothing built)",
                  "insert_cost": "sandbox"}


def _key_order_on_production(rec: dict, cfg: dict, insert_cfg: dict, prod: dict, ev: dict, worse: list[dict]) -> dict:
    """A re-key or projection whose sandbox marks and production's exact counts disagree in direction (one reads less,
    the other not). The read side is production's: its counts are over production's own granules, where the sandbox's
    marks are over generated data whose clustering, cardinality and size are not production's (a sandbox at the
    granularity floor or with values placed without the tenant can read several times more granules for the same
    prefix). What the sandbox proved still has to hold: the same rows on every served statement measured (and for a
    projection, that the server chose it), no other statement of the table reading more, the insert side within the
    limits. Never fixed by itself: `measured_on_production` (blocked) until the user's trial on one partition."""
    ev = {**ev, "basis": "production_counts_sandbox_rows", "verified_where": VERIFIED_WHERE}
    if float(prod["ratio"]) > 1 - float(cfg["min_read_gain"]):
        return _outcome("no_variant_reads_less", **ev)
    served = [r for r in rec.get("statements") or [] if r["serves"] and r.get("typical")]
    if not any(r.get("results_match") is True and r["typical"]["after"].get("ok") for r in served):
        return _outcome("production_counts_disagree", **ev)      # the same rows not shown: nothing to stand on
    if worse:
        return _outcome("regresses_other_statements", **ev, statements=[r["finding"] for r in worse])
    ic = rec.get("insert_cost")
    if not ic or not ic.get("measured"):
        return _outcome("insert_cost_not_measured", **ev, insert_cost={k: (ic or {}).get(k) for k in ("measured", "reason")})
    from .writecost import near_limit, within
    keep = {k: ic.get(k) for k in ("insert_time_ratio", "insert_time_ratio_range", "storage_ratio", "parts_ratio") if k in ic}
    if within(ic, insert_cfg) is False:
        return _outcome("insert_cost_near_limit" if near_limit(ic, insert_cfg) else "fix_costs_inserts", **ev, trade_off=True, insert_cost=keep)
    return _outcome("measured_on_production", **ev, insert_cost=keep)


def _disagreement_signs(rec: dict | None, prod: dict) -> list[str]:
    """What the records say about why the sandbox and production disagree (codes; each can move the sandbox's
    marks by several times): the sandbox's granules at the floor, few granules for the prefix in the sandbox, production
    counted over a cut of its parts."""
    out = []
    g = (rec or {}).get("granularity") or {}
    if g.get("floor_hit"):
        out.append("sandbox_granularity_floor")       # granules larger than production's, scaled: a prefix reads a whole one
    before = [r["typical"]["before"].get("selected_marks") for r in (rec or {}).get("statements") or [] if r.get("serves") and r.get("typical")]
    if before and max(b or 0 for b in before) <= 4:
        out.append("sandbox_few_granules")            # the statements read a handful of granules: a ratio of small numbers
    if (prod.get("counted_over") or {}).get("cut"):
        out.append("production_parts_cut")            # counted over the newest parts inside the row budget
    return out


def _on_trial(s: dict, rec: dict | None, cfg: dict, insert_cfg: dict, trial: dict) -> dict:
    """The user's trial on one production partition decides the read side: marks per run inside the trial partition
    against a neighbour. With the insert side within the limits on the sandbox, that is a verified win (fixed)."""
    tev = {"basis": "production_trial", "trial": {k: trial[k] for k in ("ratio", "runs_trial", "runs_neighbour", "window_hours") if k in trial}}
    if trial["ratio"] > 1 - float(cfg["min_read_gain"]):
        return _outcome("no_variant_reads_less", **tev)
    ic = (rec or {}).get("insert_cost")
    if not ic or not ic.get("measured"):
        return _outcome("insert_cost_not_measured", **tev, insert_cost={k: (ic or {}).get(k) for k in ("measured", "reason")})
    from .writecost import near_limit, within
    if within(ic, insert_cfg) is False:
        return _outcome("insert_cost_near_limit" if near_limit(ic, insert_cfg) else "fix_costs_inserts", **tev, trade_off=True,
                        insert_cost={k: ic.get(k) for k in ("insert_time_ratio", "insert_time_ratio_range", "storage_ratio", "parts_ratio") if k in ic})
    return _outcome("verified", **tev)


def _judge_sandbox(s: dict, rec: dict | None, cfg: dict, insert_cfg: dict) -> dict:
    prod = (s.get("engine_detail") or {}).get("production") or {}
    trial = (s.get("engine_detail") or {}).get("production_trial") or {}
    if s["kind"] in ("skip_index", "projection", "aggregating_projection") and trial.get("status") == "answered" and trial.get("ratio") is not None:
        return _on_trial(s, rec, cfg, insert_cfg, trial)
    if s["kind"] == "skip_index" and not s["engine_detail"].get("measurable") and prod.get("status") == "answered" \
            and (prod.get("ratio") is not None or prod.get("floor") is not None):
        got = _skip_index_on_production(s, rec, cfg, insert_cfg, prod)
        if got is not None:
            return got
    if s["kind"] == "aggregating_projection" and not s["engine_detail"].get("usable", True) and not (rec or {}).get("statements"):
        return _outcome("not_usable_as_written", columns=s["engine_detail"].get("raw_time_columns"))
    if rec is None:
        return _outcome("bench_not_run" if any(sv.get("finding") for sv in s["serves"]) else "claimed_not_measured")
    if rec.get("skip") == "no_runnable_statement":
        return _outcome("claimed_not_measured")
    if rec.get("setup_error"):
        from .blockers import error_class
        return _outcome("sandbox_could_not_run", error=error_class(rec["setup_error"]))
    rows = rec.get("statements") or []
    served = [r for r in rows if r["serves"] and r.get("typical")]
    if not served:
        return _outcome("claimed_not_measured")
    if all(not (r[run]["before"].get("read_bytes") or r[run]["before"].get("result_rows")) for r in served for run in ("typical", "heavy") if r.get(run)):
        return _outcome("parameters_match_no_rows", measured=len(served))
    if any(r.get("results_match") is False for r in rows):
        return _outcome("fix_results_differ", statements=[r["finding"] for r in rows if r.get("results_match") is False])
    kind = s["kind"]
    if kind in ("projection", "aggregating_projection") and not any(r.get("engine_used") for r in served):
        return _outcome("engine_did_not_use_it", measured=len(served))
    counted = [r for r in served if kind not in ("projection", "aggregating_projection") or r.get("engine_used")]
    # a re-key or projection on a sandbox whose granules are scaled to production's is judged on selected marks; bytes
    # are kept beside them (an aggregating projection's bytes are bound to the sandbox's scale). Skip indexes never are.
    on_marks = kind in KEY_ORDER_KINDS and bool(rec.get("granularity"))
    field = "selected_marks" if on_marks else "read_bytes"
    gain_t = _weighted(counted, "typical", field)
    heavy_rows = [r for r in counted if r.get("heavy")]
    gain_h = _weighted(heavy_rows, "heavy", field) if heavy_rows else None

    def marks_win(r: dict) -> bool:
        b, a = (r["typical"]["before"].get(field) or 0), (r["typical"]["after"].get(field) or 0)
        return bool(b) and a / b <= 1 - cfg["min_read_gain"] and r.get("results_match") is not False and r["typical"]["after"].get("ok")
    wins = [r for r in counted if (marks_win(r) if on_marks else r.get("verdict") == "win")]
    worse = [r for r in rows if not r["serves"] and r.get("typical") and r["typical"]["after"].get("ok") and
             (r["typical"]["before"].get("read_bytes") or 0) > 0 and
             r["typical"]["after"]["read_bytes"] / r["typical"]["before"]["read_bytes"] > cfg["regression_ratio"]]
    ev = {"read_ratio_typical": None if gain_t is None else round(gain_t, 4), "read_ratio_heavy": None if gain_h is None else round(gain_h, 4),
          "served_measured": len(counted), "served_wins": len(wins), "others_measured": sum(1 for r in rows if not r["serves"] and r.get("typical"))}
    if on_marks:
        b = _weighted(counted, "typical")
        ev.update(judged_on="selected_marks", read_ratio_bytes=None if b is None else round(b, 4),
                  granularity={k: rec["granularity"].get(k) for k in ("index_granularity", "rows_per_mark_real", "share", "floor_hit")})
    reads_less = gain_t is not None and gain_t <= 1 - cfg["min_read_gain"] and bool(wins) and (gain_h is None or gain_h <= 1.0)
    if kind == "skip_index" and not s["engine_detail"].get("measurable"):
        return _outcome("skip_index_locality_unknown", **ev, locality_basis=s["engine_detail"].get("locality_basis"), measured_gain=reads_less)
    prod = (s.get("engine_detail") or {}).get("production") or {}
    if kind in KEY_ORDER_KINDS and prod.get("status") == "answered" and prod.get("ratio") is not None and gain_t is not None:
        # the second opinion: production's rows per key prefix. More than locality_disagree_factor apart:
        # not judged, both numbers shown
        lo = float(cfg["locality_ratio_floor"])
        a, c = max(gain_t, lo), max(float(prod["ratio"]), lo)
        ev.update(_production_evidence(prod))
        ev["basis"] = "sandbox_marks_and_production_counts" if on_marks else "sandbox_and_production_counts"
        if max(a, c) / min(a, c) > float(cfg["locality_disagree_factor"]):
            ev.update(sandbox_ratio=round(gain_t, 4), production_ratio=prod["ratio"], disagreement=round(max(a, c) / min(a, c), 2),
                      why_they_may_differ=_disagreement_signs(rec, prod))
            exact = str(prod.get("granule_basis") or "").startswith("exact") and not prod.get("estimate")
            if not exact:
                return _outcome("production_counts_disagree", **ev)
            if not (reads_less and float(prod["ratio"]) <= 1 - cfg["min_read_gain"]):
                return _key_order_on_production(rec, cfg, insert_cfg, prod, ev, worse)
            # both read less, by different amounts: the sandbox's win stands (verified below); production's exact count
            # is shown beside it as the expected size on production's data
            ev["size_on_production"] = "production counts (simulated by aggregates; nothing built)"
    if worse:
        return _outcome("regresses_other_statements", **ev, statements=[r["finding"] for r in worse])
    if not reads_less:
        if all("already reads little" in (r.get("reason") or "") for r in served):
            return _outcome("already_cheap_measured", **ev)
        return _outcome("no_variant_reads_less", **ev)
    if kind == "dedup_on_read":
        return _outcome("verified", **ev)
    ic = rec.get("insert_cost")
    if ic is None:
        return _outcome("verified", **ev, insert_cost={"measured": False, "reason": "not_measured"})
    if not ic.get("measured"):
        return _outcome("insert_cost_not_measured", **ev, insert_cost={k: ic.get(k) for k in ("measured", "reason")})
    from .writecost import near_limit, within
    if within(ic, insert_cfg) is False:
        return _outcome("insert_cost_near_limit" if near_limit(ic, insert_cfg) else "fix_costs_inserts", **ev, trade_off=True,
                        insert_cost={k: ic.get(k) for k in ("insert_time_ratio", "insert_time_ratio_range", "storage_ratio", "parts_ratio")
                                     if k in ic})
    return _outcome("verified", **ev)


def outcomes(doc: dict, bench: dict | None, bench_settings: dict | None = None) -> dict:
    """Each suggestion's measured numbers, verdict and outcome, from bench.json's `advisor` record (the largest scale
    that proved it). In place; returns doc."""
    from .writecost import settings_of as wc_settings
    cfg = settings_of(doc.get("settings"))
    insert_cfg = wc_settings(bench_settings)
    recs = {}
    for sc in ((bench or {}).get("advisor") or {}).get("scales") or []:     # the largest scale last: its record wins
        for r in sc.get("results") or []:
            recs[r["fingerprint"]] = {**r, "fraction": sc.get("fraction")}
    for s in doc["table_suggestions"]:
        rec = recs.get(s["fingerprint"])
        s["outcome"] = judge(s, rec, cfg, insert_cfg)
        from . import indexadd      # a skip index or projection verified in the sandbox: an index to add, whatever it costs inserts
        s["outcome"] = indexadd.ch_outcome(s, s["outcome"], rec)
        s["verdict"] = VERDICT_OF[s["outcome"]["reason"]]
        pe = (s["outcome"].get("evidence") or {}).get("production")
        if pe and pe.get("ratio") is not None:
            # counted on production, not built: an expected ratio with its spread, never a measured win
            s["read_gain"] = {**s["read_gain"], "read_ratio_production": pe["ratio"], "production_spread": pe.get("spread"),
                              "production_floor": pe.get("floor"), "production_basis": "simulated by aggregates on production"
                              + (" (estimate: granules from rows per mark)" if pe.get("estimate") else "")}
        if not rec:
            continue
        by_ref = {r["statement"]: r for r in rec.get("statements") or []}
        for sv in s["serves"]:
            r = by_ref.get(sv["statement"])
            if r and r.get("typical"):
                sv["claimed"] = False
                sv["measured"] = {run: {"before_bytes": r[run]["before"].get("read_bytes"), "after_bytes": r[run]["after"].get("read_bytes"),
                                        "before_rows": r[run]["before"].get("read_rows"), "after_rows": r[run]["after"].get("read_rows"),
                                        "verdict": r[run]["verdict"], "results_match": r[run]["results_match"]}
                                  for run in ("typical", "heavy") if r.get(run)}
                sv["verdict"] = r.get("verdict")
                if "engine_used" in r:
                    sv["engine_used"] = r["engine_used"]
            elif r and r.get("skipped"):
                sv["skipped"] = r["skipped"]
        s["others_measured"] = [{"statement": r["statement"], "finding": r["finding"], "read_ratio": _ratio(r)}
                                for r in rec.get("statements") or [] if not r["serves"] and r.get("typical")]
        ev = s["outcome"].get("evidence") or {}
        s["read_gain"] = {**s["read_gain"], "basis": "measured", "read_ratio_typical": ev.get("read_ratio_typical"),
                          "read_ratio_heavy": ev.get("read_ratio_heavy"), "measured_load_share": _measured_share(s),
                          "statements_measured": ev.get("served_measured", 0)}
        if rec.get("storage_delta_bytes") is not None:
            s["size"] = {"bytes_sandbox": rec["storage_delta_bytes"], "table_bytes_sandbox": rec.get("table_bytes"),
                         "basis": "sandbox scale" + (f" {rec.get('fraction')}" if rec.get("fraction") is not None else "")}
        if rec.get("insert_cost") is not None:
            ic = rec["insert_cost"]
            s["write_cost"] = {k: ic.get(k) for k in ("measured", "reason", "rows", "blocks", "insert_time_ratio", "written_bytes_ratio",
                                                      "storage_ratio", "parts_ratio", "within", "thresholds", "rounds",
                                                      "insert_time_ratio_range", "near_limit") if k in ic}
        elif s["kind"] in TABLE_KINDS:
            s["write_cost"] = {"measured": False, "reason": "reads_no_less" if s["verdict"] != "verified" else "not_measured"}
        if rec.get("trials"):
            s["engine_detail"]["trials_measured"] = rec["trials"]
            s["engine_detail"]["granularity_chosen"] = rec.get("granularity")
            s["ddl"] = rec.get("ddl") or s["ddl"]
        for k in ("setup_s", "setup_notes"):
            if rec.get(k):
                s["engine_detail"][f"{k}_sandbox" if k == "setup_s" else k] = rec[k]
    _supersede(doc, cfg)
    doc["summary"] = {**doc.get("summary", {}), **summarize(doc["tables"], doc["table_suggestions"])}
    return doc


def _ratio(r: dict) -> float | None:
    b, a = (r["typical"]["before"].get("read_bytes") or 0), (r["typical"]["after"].get("read_bytes") or 0)
    return round(a / b, 4) if b else None


def _measured_share(s: dict) -> float | None:
    """The share of the table's load carried by the served statements that were measured (claimed ones left out)."""
    if not any(sv.get("weight_share") is not None for sv in s["serves"]):
        return None
    return round(sum(sv.get("weight_share") or 0 for sv in s["serves"] if sv.get("claimed") is False), 6)


def _supersede(doc: dict, cfg: dict) -> None:
    """A verified re-key matched by a verified projection with the same leading order (`projection_over_rekey` of its
    gain and of its served load) is not needed: the projection is the smaller change."""
    for rk in [s for s in doc["table_suggestions"] if s["kind"] == "ordering_key" and s["verdict"] == "verified"]:
        new = rk["engine_detail"]["new_key"]
        g_rk = 1 - (rk["read_gain"].get("read_ratio_typical") or 1)
        for p in doc["table_suggestions"]:
            if p["kind"] != "projection" or p["table"] != rk["table"] or p["verdict"] != "verified":
                continue
            order = p["engine_detail"]["order_by"]
            if new[:len(order)] != order:
                continue
            g_p = 1 - (p["read_gain"].get("read_ratio_typical") or 1)
            w_p, w_rk = (sum(sv.get("weight") or 0 for sv in x["serves"]) for x in (p, rk))
            if g_p >= cfg["projection_over_rekey"] * g_rk and w_p >= cfg["projection_over_rekey"] * w_rk:
                rk["outcome"] = _outcome("a_projection_serves_it", projection=p["id"])
                rk["verdict"] = VERDICT_OF["a_projection_serves_it"]
                break


# ---- what findings.json and the bundle carry -------------------------------------------------------------------

SUGGESTION_FIELDS = ("id", "fingerprint", "engine", "kind", "table", "ddl", "serves", "read_gain", "write_cost", "size", "verdict", "basis",
                     "engine_detail", "outcome", "others_measured")


def for_findings(doc: dict | None) -> list[dict]:
    """The suggestions in the shared shape (run_bundle.schema.json $defs.table_suggestion; advisor.py's `shared` sends
    the same), ClickHouse extras under `engine_detail`. Local: a FINAL rewrite's statement is still in it; `for_upload`
    is what findings.json and the bundle carry."""
    out = []
    for s in (doc or {}).get("table_suggestions") or []:
        x = {k: s.get(k) for k in SUGGESTION_FIELDS if k in s}
        ed = s.get("engine_detail") or {}
        x["name"] = ed.get("index") or ed.get("projection") or ed.get("copy")
        x["engine_detail"] = {k: v for k, v in ed.items() if k != "trials"}
        out.append(x)
    return out


UPLOAD_FORBIDDEN = ("sql", "rewrite_sql", "text", "params", "baseline_sql", "normalized_text")


def for_upload(doc: dict | None) -> list[dict] | None:
    """The suggestions as the bundle carries them: no statement text, no rewritten SQL, no parameter values. The DDL
    stays: it names the table and its columns only."""
    if not doc:
        return None
    out = []
    for s in for_findings(doc):
        ed = {k: v for k, v in (s.get("engine_detail") or {}).items() if k not in UPLOAD_FORBIDDEN}
        serves = [{k: sv.get(k) for k in ("statement", "finding", "sql_from", "located", "file", "line", "site_ids", "weight", "weight_share",
                                          "weight_basis", "claimed", "measured", "verdict", "engine_used") if k in sv} for sv in s.get("serves") or []]
        out.append({**{k: v for k, v in s.items() if k not in ("engine_detail", "serves")}, "engine_detail": ed, "serves": serves})
    return out
