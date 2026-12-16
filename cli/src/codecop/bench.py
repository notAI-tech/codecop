"""Stages 4 and 5, sandbox and benchmark.

Build a throwaway server (ClickHouse or Postgres, see engines/), load generated
data at each scale, then run every candidate's baseline and variants and record
what each one read. Rows and bytes read lead; wall-clock time on a laptop is
secondary. On Postgres "bytes read" is shared buffers touched x 8 kB.

A variant is a win only when it reads meaningfully less and, if it promised the
same results, returns the same rows. Everything else is recorded as what it is:
no change, slower, different results, or failed with the server's own message.

Realism (`realism`, all on by default):
  sizes     columns have the sizes the profile states (sizes.py): wide rows make small granules
  content   lengths vary and text has the shape of its content kind, so it compresses like real payloads
  physical  a deduplicating table holds duplicate row versions, parts stay as loaded, a variant's copy keeps the part layout
  fit       with a real workload: each matched baseline is compared with production and the fixtures are corrected (fidelity.py)
Every baseline that production knows gets a fidelity grade either way.

Statements production ran (observed.py, catalog_profile.py): at each scale their fixtures get the share of the sandbox
table that holds production's median rows read inside the run's time window (target_shares), and after the load their
time window ends where the loaded data ends (anchor_times). A run whose values match no row where production's typical
run returns rows is measured and not judged (`parameters_match_no_rows`).

Groups. Candidates that share no table (nor a relation) are loaded and measured group by group, largest first; the
tables of a group are dropped before the next one is loaded. Groups are joined while the peak memory the groups so far
needed per planned byte says they fit in `group_memory_share` of the server's memory limit (plan_groups, take_group);
each scale records its groups with their peak memory (`scales[].groups`).
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import time
from datetime import datetime, timezone

from . import __version__
from . import blockers as blockers_mod, datagen, engines, fidelity, parts as parts_mod, relations as relations_mod, sizes
from . import benchorder, livescan, resources as resources_mod, testdata
from .access import query_filters
from .datagen import REALISM, ProfileError, base_type, place_fixtures
from .engines.base import Measurement, QueryError, SandboxError, split_limit
from .engines.clickhouse import quote_ident, quote_table, undo_statements  # noqa: F401  (ClickHouse's undo, kept importable from here)
from .writecost import settings_of as writecost_settings

WIN_RATIO = 0.8        # a win reads at most 80% of the baseline's bytes or rows
WORSE_RATIO = 1.15
# Above this a share stops being printed as a percentage: "reads 9000000% of the bytes" is a baseline that read
# two pages, not a measurement. The sentence then gives both absolute figures.
MAX_SHARE_SHOWN = 10.0
LIMIT_NO_ORDER = re.compile(r"\bLIMIT\b", re.I)
# A setup made only of these adds a way to reach rows and can not change which rows a query returns.
ACCESS_PATH_ONLY = re.compile(
    r"^\s*(?:CREATE\s+(?:UNIQUE\s+)?INDEX\b|CREATE\s+STATISTICS\b|ANALYZE\b|VACUUM\b|"
    r"ALTER\s+TABLE\s+\S+\s+(?:ADD|MATERIALIZE)\s+(?:INDEX|PROJECTION)\b|\{\s*\"createIndexes\"\s*:)", re.I)


MIN_TABLE_ROWS = 1000       # a scaled-down table keeps at least this many rows (setting min_table_rows under [bench])

# Columns no statement reads (`[bench] fill_unread_columns`, ClickHouse): a wide text column that no statement, variant,
# index, projection, key or relation of the run names gets filler of the same length per row (datagen.shaped_text). The
# row keeps its width, so granules, parts and every byte a statement reads are the same; what is saved is making and
# compressing text nobody looks at (on a table of very wide rows, most of its load). Only columns at least this wide on
# average (`[bench] fill_unread_min_bytes`) are filled: narrow ones cost nothing to make.
FILL_UNREAD_MIN_BYTES = 256
RANGED_LOAD = "direct"      # `[bench] ranged_load`: how parts cut by time are built (ClickHouse): "direct" or "copy" (as before)
IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# a statement that reads every column: SELECT *, t.*, a column list by regular expression
STAR_RE = re.compile(r"(?:\bSELECT\s+(?:DISTINCT\s+)?|,\s*|\.)\*(?![\w*])|\bCOLUMNS\s*\(", re.I)
COPY_RE = re.compile(r"\s*(?:INSERT\s+INTO|CREATE\s+(?:OR\s+REPLACE\s+)?TABLE)\s+[`\"\w.]+(?:\s*\([^)]*\))?(?:\s+ENGINE\s*=.*?)?\s+(?:AS\s+)?SELECT\s+\*\s+FROM\s+[`\"\w.]+\s*;?\s*$", re.I | re.S)
# fields of a candidate or plan that are words for people, not statements (their column names do not keep a column);
# the table definitions name every column
PROSE_KEYS = {"table_definitions", "title", "causes", "assumptions", "reason", "why", "note", "notes", "description",
              "explanation", "summary", "label", "rationale", "evidence"}


def statement_texts(*docs) -> list[str]:
    """Every string inside these documents (candidates, variants, plans): the statements the run may send."""
    out: list[str] = []

    def walk(x) -> None:
        if isinstance(x, str):
            if len(x) > 2:
                out.append(x)
        elif isinstance(x, dict):
            for k, v in x.items():
                if k not in PROSE_KEYS:
                    walk(v)
        elif isinstance(x, (list, tuple)):
            for v in x:
                walk(v)
    for d in docs:
        walk(d)
    return out


def advisor_statements(doc: dict | None) -> dict | None:
    """What the advisor may send to the sandbox: its runnable statements and the suggestions it can measure (their DDL,
    their rewrites). A suggestion the advisor already found no runnable statement for (`claimed_not_measured`) is left out,
    and so is the advisor's description of each table's workload: neither is run. A statement that still names a filled
    column is caught when it runs (ClickHouseSandbox.filled_reads)."""
    if not doc:
        return None
    return {"runnable": doc.get("runnable"),
            "table_suggestions": [s for s in doc.get("table_suggestions") or []
                                  if ((s.get("outcome") or {}).get("reason") or "") != "claimed_not_measured"]}


class ReadColumns:
    """Which columns the run's statements may read: every identifier any of its statements names (case-insensitive), and
    whether a statement that names a table reads all of its columns (SELECT *). Over-inclusive on purpose: a word that
    only looks like a column keeps the column."""

    def __init__(self, texts: list[str], min_bytes: int = FILL_UNREAD_MIN_BYTES):
        self.texts = [t for t in texts if t]
        self.tokens = {m.lower() for t in self.texts for m in IDENT_RE.findall(t)}
        self.min_bytes = int(min_bytes)
        self._star: dict[str, bool] = {}

    def reads_all(self, table: str) -> bool:
        short = table.split(".")[-1].strip('`"').lower()
        if short not in self._star:
            pat = re.compile(rf"\b{re.escape(short)}\b", re.I)
            # a copy of the table (a variant's INSERT ... SELECT * or CREATE ... AS SELECT *) moves the filler with
            # the rows; the statements then read the copy by the same column names
            self._star[short] = any(pat.search(t) and STAR_RE.search(t) and not COPY_RE.match(t) for t in self.texts)
        return self._star[short]

    def unread(self, sb, name: str, columns: list[dict], fixtures: list[dict] | None, relations: list[dict]) -> list[str]:
        """The wide text columns of `name` to fill: none when a statement reads the whole table."""
        if self.reads_all(name):
            return []
        keep = {c.lower() for c in self.tokens}
        # what the table itself reads: its keys, version and TTL (engine_full), skip indexes, projections, constraints,
        # and the expressions of the columns it computes (a MATERIALIZED length(text) keeps the text)
        try:
            facts = sb.rows("SELECT sorting_key, partition_key, primary_key, sampling_key, engine_full, create_table_query FROM system.tables "
                            "WHERE database = {d:String} AND name = {t:String}",
                            {"t": name.split(".")[-1], "d": name.split(".")[0] if "." in name else sb.database})
            defaults = sb.rows("SELECT name, default_expression FROM system.columns WHERE database = {d:String} AND table = {t:String}",
                               {"t": name.split(".")[-1], "d": name.split(".")[0] if "." in name else sb.database})
            indexes = sb.rows("SELECT expr FROM system.data_skipping_indices WHERE database = {d:String} AND table = {t:String}",
                              {"t": name.split(".")[-1], "d": name.split(".")[0] if "." in name else sb.database})
        except QueryError:
            return []
        for f in facts:
            for k in ("sorting_key", "partition_key", "primary_key", "sampling_key", "engine_full"):
                keep |= {m.lower() for m in IDENT_RE.findall(str(f.get(k) or ""))}
            q = str(f.get("create_table_query") or "")
            tail = re.search(r"\b(?:PROJECTION|CONSTRAINT|INDEX)\b", q)
            if tail:
                keep |= {m.lower() for m in IDENT_RE.findall(q[tail.start():])}
        for ix in indexes:
            keep |= {m.lower() for m in IDENT_RE.findall(str(ix.get("expr") or ""))}
        keep |= {str(v.get("column") or "").lower() for f in fixtures or [] for v in f.get("values") or []}
        keep |= {str(s.get("column") or "").lower() for f in fixtures or [] for s in f.get("size_factors") or []}
        for r in relations:
            if r.get("table") == name:
                keep |= {str(r.get("column") or "").lower()} | {str(s.get("column") or "").lower() for s in r.get("same_as_parent") or []}
            if r.get("parent") == name:
                keep |= {str(r.get("parent_column") or "").lower()} | {str(s.get("parent_column") or "").lower() for s in r.get("same_as_parent") or []}
        computed = {str(d["name"]).lower(): {m.lower() for m in IDENT_RE.findall(str(d.get("default_expression") or ""))} for d in defaults}
        changed = True
        while changed:
            more = set().union(*(computed.get(c, set()) for c in keep)) - keep if keep else set()
            changed = bool(more)
            keep |= more
        out = []
        for c in columns:
            if c.get("kind") != "text" or c["name"].lower() in keep:
                continue
            if (sizes.mean_bytes(c) or float(c.get("avg_len") or 0)) >= self.min_bytes:
                out.append(c["name"])
        return sorted(out)


def sandbox_rows(real_rows: int, max_rows: int, fraction: float, least: int = MIN_TABLE_ROWS) -> int:
    """Rows to generate: the real count up to `max_rows`, times the scale; at least `least`, so a small scale still has
    rows to filter, but never more than the real table holds. A configuration table of a few rows stays that small: as 1,000 it
    would make a query that reads it whole read far more than production reads."""
    real = max(int(real_rows or 0), 1)
    return max(int(min(real, max_rows) * fraction), min(int(least), real, max_rows), 1)


def capped_max_rows(sb, name: str, max_rows: int) -> int:
    """`max_rows` for this table: lower when the byte budget caps it (sizecap.py; `sb.row_caps`, set by run)."""
    cap = (getattr(sb, "row_caps", None) or {}).get(name)
    return min(int(max_rows), int(cap["max_rows"])) if cap else max_rows


def scaled_columns(columns: list[dict], rows: int, real_rows: int) -> list[dict]:
    """Shrink key cardinalities with the table, so rows per key stay roughly as in production.

    A key with more distinct values than a tenth of the real table (user ids, hashes) scales
    down with the data. A small dimension (a few thousand tenants) keeps its real size."""
    out = []
    ratio = rows / max(real_rows, 1)
    for c in columns:
        c = dict(c)
        if c.get("kind") == "key" and c.get("distinct"):
            d = int(c["distinct"])
            if d > max(real_rows, 1) / 10:
                d = max(int(d * ratio), 1)
            c["distinct"] = max(min(d, rows), 1)
        out.append(c)
    return out


def estimated_row_bytes(columns: list[dict], realism: tuple = (), fixtures: list[dict] | None = None) -> int:
    """Rough bytes on disk per generated row. Random text does not compress, so it dominates; shaped content
    (realism "content") compresses by about its kind's ratio. A fixture's heavier rows count by their share."""
    total = 0.0
    for c in columns:
        if c.get("kind") == "text":
            stated = sizes.mean_bytes(c) if "sizes" in realism else None
            size = stated or float(c.get("avg_len") or 40)
            if stated and "content" in realism:
                size /= sizes.compress_ratio(c)
            for f in fixtures or []:
                factor = next((float(x.get("factor") or 1) for x in f.get("size_factors") or [] if x.get("column") == c["name"]), 1.0)
                size *= 1 + min(max(float(f.get("share") or 0), 0.0), 0.5) * max(factor - 1, 0)
            total += size
        elif c.get("kind") == "expr":
            total += 200
        else:
            total += 16
    return max(int(total), 16)


def fit_rows(rows: int, columns: list[dict], free_bytes: int, copies: int, realism: tuple = (), fixtures: list[dict] | None = None,
             per_row: float | None = None) -> int:
    """Shrink a table so that it and the variant copies built from it fit in the sandbox's free disk.

    `per_row`: the bytes a row of this table took on disk at a smaller scale, indexes included. It replaces the
    estimate, which knows nothing of the table's indexes: a table with ten of them took four times its estimate."""
    budget = free_bytes * 0.6
    need = rows * (per_row or estimated_row_bytes(columns, realism, fixtures)) * copies
    return rows if need <= budget or budget <= 0 else max(int(rows * budget / need), min(MIN_TABLE_ROWS, rows))


DISK_SHARE = 0.4        # of the sandbox's free disk, for all tables of one scale together: loading and merging need room on top


def share_disk(needs: dict[str, int], free_bytes: int, share: float = DISK_SHARE) -> dict[str, float]:
    """How much of its wanted rows each table gets so that all of them together fit: table name -> factor (1.0 = all).

    `needs` is each table's estimated bytes, copies included. Small tables are left whole; the large ones shrink by one
    common factor. Without this each table was fitted against the free disk on its own, and several large tables
    (or one very wide one) filled the disk between them."""
    budget = free_bytes * share
    total = sum(needs.values())
    if budget <= 0 or total <= budget:
        return dict.fromkeys(needs, 1.0)
    small = {n for n, v in needs.items() if v <= budget * 0.05}
    large_total = total - sum(needs[n] for n in small)
    factor = max((budget - sum(needs[n] for n in small)) / large_total, 0.0) if large_total else 1.0
    return {n: 1.0 if n in small else min(factor, 1.0) for n in needs}


DEDUPLICATING_ENGINE = re.compile(r"\bENGINE\s*=\s*(?:Replicated|Shared)?(?:Replacing|Coalescing|Collapsing|VersionedCollapsing|Aggregating|Summing)MergeTree\b", re.I)


def sorting_key(create_sql: str) -> list[str]:
    """The bare column names of a table's ORDER BY, in order; [] when the key holds an expression or there is none."""
    from .access import key_parts
    from .apply.clickhouse import clause
    span = clause(create_sql or "", r"ORDER\s+BY")
    if not span:
        return []
    parts = [p.strip().strip("`\"") for p in key_parts(create_sql[span[0]:span[1]])]
    return parts if parts and all(re.fullmatch(r"\w+", p) for p in parts) else []


def unique_key_pins(definition: dict, columns: list[dict], fixtures: list[dict]) -> tuple[list[dict], list[str]]:
    """The columns to generate, without the pinned values that would make other rows versions of a fixture's row.

    A deduplicating table (ReplacingMergeTree and the like) keeps one row per sorting key under FINAL and after a
    merge. A fixture that sets every column of that key is then one row, and when the profile pins the same value on
    other rows of a key column, those rows hold the same key: FINAL keeps whichever was inserted last, so the fixture's
    other values (the tenant a row belongs to) were there or gone by the order of the generated rows. Those pins
    are left out on this table; returns the columns and a note per value left out."""
    if not DEDUPLICATING_ENGINE.search(definition.get("create_sql") or ""):
        return columns, []
    key = sorting_key(definition.get("create_sql") or "")
    taken: dict[str, set[str]] = {}
    for f in fixtures or []:
        values = {v.get("column"): str(v.get("value")) for v in f.get("values") or [] if v.get("column")}
        if key and all(k in values for k in key):
            for k in key:
                taken.setdefault(k, set()).add(values[k])
    if not taken:
        return columns, []
    out, notes = [], []
    for c in columns:
        pins = c.get("pinned") or []
        kept = [p for p in pins if str(p.get("value")) not in taken.get(c["name"], set())]
        if len(kept) != len(pins):
            notes.append(f"{c['name']}: a value a fixture sets on the whole sorting key is not also pinned on other rows "
                         "(on a deduplicating table those rows would be versions of the fixture's row)")
            c = {**c, "pinned": kept}
        out.append(c)
    return out, notes


def copies_of(sb, rank: dict, name: str) -> int:
    """1, or 2 when a variant re-keys, re-types or partitions the table: it copies it once."""
    return 1 + any(v["kind"] in sb.copy_kinds and name in c["tables"] for c in rank["candidates"] for v in c["variants"])


def held_bytes(sb, names: list[str]) -> dict[str, int]:
    """Bytes on disk the sandbox holds now for each of these tables (0 for one not built yet). ClickHouse only."""
    if getattr(sb, "engine", "") != "clickhouse" or not hasattr(sb, "table_stats"):
        return {}
    out = {}
    for n in names:
        try:
            out[n] = int(sb.table_stats(n).get("bytes_on_disk") or 0)
        except (QueryError, SandboxError, AttributeError):
            out[n] = 0
    return out


def released_bytes(sb, names: list[str]) -> int:
    """Bytes on disk of tables kept loaded after their group (keep_released_tables), either engine."""
    total = 0
    for n in names:
        try:
            total += int(sb.table_stats(n).get("bytes_on_disk") or 0)
        except (QueryError, SandboxError, AttributeError):
            pass
    return total


def drop_released(sb, names: list[str]) -> None:
    """Drop tables kept after their group: a later load needs their disk (or the run is not kept)."""
    if not names:
        return
    if hasattr(sb, "release"):
        sb.release(list(names))
    else:
        for n in names:
            try:
                sb.execute(f"DROP TABLE IF EXISTS {n}")
            except QueryError:
                pass
    for n in names:
        if isinstance(getattr(sb, "loaded", None), dict):
            sb.loaded.pop(n, None)
    sb.releasable = set(getattr(sb, "releasable", None) or ()) - set(names)


def sizing(sb, rank: dict, by_name: dict, max_rows: int, fraction: float, least: int, row_bytes: dict, realism: tuple,
           free: int) -> tuple[dict[str, float], dict[str, int]]:
    """(factor per table from share_disk, rows per table as planned) for a scale, against `free` bytes of disk."""
    wanted = {d["name"]: sandbox_rows(by_name[d["name"]]["rows"], capped_max_rows(sb, d["name"], max_rows), fraction, least)
              for d in rank["table_definitions"] if d["name"] in by_name}
    needs = {n: w * (row_bytes.get(n) or estimated_row_bytes(by_name[n]["columns"], realism, by_name[n].get("fixtures"))) * copies_of(sb, rank, n)
             for n, w in wanted.items()}
    factors = share_disk(needs, free) if needs else {}
    rows = {n: fit_rows(max(int(w * factors.get(n, 1.0)), min(w, 1000)), by_name[n]["columns"], free, copies_of(sb, rank, n), realism,
                        by_name[n].get("fixtures"), row_bytes.get(n)) for n, w in wanted.items()}
    return factors, rows


def target_shares(profile: dict, rows: dict[str, int], reach: dict[tuple[str, str], float] | None = None) -> tuple[dict, list[dict]]:
    """Shares of the sandbox tables for the fixtures that state how many rows a run reads (`target_rows`, the statements
    production ran: catalog_profile.fixture_for), for this scale's table sizes. Returns a copy of the profile and one
    record per fixture.

    The fixture holds production's median rows read per run inside the run's time window: share = target rows over the
    table's rows times the share of them inside the window (datagen.window_share for a generated time; `reach`,
    (table, fixture id) -> the share measured on the loaded table, for a time the profile writes as an expression). The
    share is at most fidelity.MAX_SHARE; a fixture that would need more says so (`capped`): its runs read fewer rows than
    production's because the sandbox table is smaller, and the grade says `scale_bound`. The share is the ceiling the fit
    may lower (`share_estimated`), as any profile's estimate is."""
    out = copy.deepcopy(profile)
    notes = []
    for t in out.get("tables") or []:
        n = int(rows.get(t["name"]) or 0)
        if n <= 0:
            continue
        cols = {c["name"]: c for c in t.get("columns") or []}
        for f in t.get("fixtures") or []:
            if f.get("target_rows") is None:
                continue
            win = f.get("window") or {}
            hours = float(win.get("hours") or 24)
            known = [datagen.window_share(cols[c], hours) for c in win.get("columns") or [] if c in cols]
            measured = (reach or {}).get((t["name"], str(f.get("id"))))
            inside = measured if measured is not None else min([k for k in known if k], default=None)
            basis = ("measured on the loaded table" if measured is not None else "the generated spread of the time column" if inside is not None
                     else "no time window on this table" if not win.get("columns") else "unknown (the time column is an expression): the whole table")
            inside = inside if inside and inside > 0 else 1.0
            want = float(f["target_rows"]) / (n * inside)
            share = min(max(want, fidelity.MIN_SHARE), fidelity.MAX_SHARE)
            f["share"] = round(share, 7)
            f["share_estimated"] = f["share"]
            notes.append({"table": t["name"], "fixture": f.get("id"), "target_rows": int(f["target_rows"]), "table_rows": n,
                          "inside_window": round(inside, 6), "inside_basis": basis, "share": f["share"], "capped": want > fidelity.MAX_SHARE})
    return out, notes


def time_columns_newest(sb, cand: dict, types_of) -> tuple[datetime | None, str]:
    """The newest time the candidate's time-bounded columns hold in the loaded tables, and which column it was."""
    o = cand.get("observed") or {}
    wanted = {p["column"]: p.get("epoch_unit") for p in (o.get("params") or {}).values() if p.get("time") and p.get("column")}
    best, basis = None, ""
    if getattr(sb, "engine", "") != "clickhouse":
        return best, basis
    for table in cand.get("tables") or []:
        types = types_of(table)
        for col, unit in wanted.items():
            if col not in types:
                continue
            try:
                got = sb.rows(f"SELECT toString(max({quote_ident(col)})) AS v FROM {quote_table(table)}")[0]["v"]
            except (QueryError, IndexError, KeyError):
                continue
            when = _as_time(got, unit)
            if when and (best is None or when > best):
                best, basis = when, f"the newest {table}.{col} in the sandbox"
    return best, basis


def _as_time(text, unit: str | None) -> datetime | None:
    s = str(text or "").strip()
    if not s:
        return None
    if unit and re.fullmatch(r"\d+", s):
        from .observed import EPOCH_SCALE
        v = int(s) / EPOCH_SCALE.get(unit, 1)
        return datetime.fromtimestamp(v, tz=timezone.utc) if v > 86_400 else None
    try:
        when = datetime.fromisoformat(s.replace(" ", "T")[:26])
    except ValueError:
        return None
    when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
    return when if when.year > 1971 else None


def anchor_times(sb, candidates: list[dict], clock: str | None) -> list[dict]:
    """Put each observed statement's time window where the sandbox's data is: it ends at the newest time its bounded
    columns hold (the data of an agent's profile often ends days before today), else at the benchmark's clock. The
    parameters are changed in place; one record per candidate: {finding, end, hours, basis}."""
    from .observed import time_value
    cache: dict[str, dict] = {}

    def types_of(table: str) -> dict:
        if table not in cache:
            try:
                cache[table] = sb.column_types(table)
            except (QueryError, SandboxError):
                cache[table] = {}
        return cache[table]

    fallback = _as_time(clock, None) if clock else None
    out = []
    for c in candidates:
        o = c.get("observed") or {}
        specs = {n: p["time"] for n, p in (o.get("params") or {}).items() if p.get("time") and n in (c.get("params") or {})}
        if not specs:
            continue
        hours = float(o.get("time_window_hours") or 24)
        end, basis = time_columns_newest(sb, c, types_of)
        if end is None:
            end, basis = fallback, "the benchmark's clock"
        if end is None:
            continue
        for name, spec in specs.items():
            c["params"][name] = time_value(spec, end, hours)
        c["time_window"] = {"end": end.strftime("%Y-%m-%d %H:%M:%S"), "hours": hours, "basis": basis}
        out.append({"finding": c["finding"], **c["time_window"]})
    return out


def measured_reach(sb, rank: dict, profile: dict) -> dict[tuple[str, str], float]:
    """(table, fixture id) -> the share of the loaded table's rows inside the candidate's window, for the fixtures whose
    window column the profile writes as an expression (window_share can not say). Read on the loaded table, with the
    window the candidate runs with (anchor_times)."""
    by_finding = {c["finding"]: c for c in rank["candidates"]}
    out: dict[tuple[str, str], float] = {}
    if getattr(sb, "engine", "") != "clickhouse":
        return out
    for t in profile.get("tables") or []:
        cols = {c["name"]: c for c in t.get("columns") or []}
        for f in t.get("fixtures") or []:
            win = f.get("window") or {}
            fid = str(f.get("id") or "").split("~")[0]
            cand = by_finding.get(fid)
            todo = [c for c in win.get("columns") or [] if c in cols and datagen.window_share(cols[c], float(win.get("hours") or 24)) is None]
            if f.get("target_rows") is None or not todo or not cand or not cand.get("time_window"):
                continue
            end = cand["time_window"]["end"]
            hours = float(cand["time_window"]["hours"])
            col = todo[0]
            try:
                r = sb.rows(f"SELECT countIf({quote_ident(col)} >= toDateTime({{e:String}}, 'UTC') - toIntervalSecond({int(hours * 3600)}) "
                            f"AND {quote_ident(col)} <= toDateTime({{e:String}}, 'UTC')) / greatest(count(), 1) AS r FROM {quote_table(t['name'])}",
                            {"e": end})
                out[(t["name"], str(f.get("id")))] = max(float(r[0]["r"] or 0), 1e-6)
            except (QueryError, IndexError, KeyError, ValueError):
                continue
    return out


MIN_SCALE_GROWTH = 2.0      # a scale whose tables can not grow by this factor over the previous one is skipped (setting min_scale_growth)


def scale_growth(sb, rank: dict, profile: dict, max_rows: int, fraction: float, previous: dict[str, int], row_bytes: dict,
                 min_table_rows: int | None = None) -> tuple[float, dict[str, int]]:
    """(the most any table grows over `previous`, rows per table as planned) for the next scale, before anything is loaded.

    The plan counts the disk the previous scale's tables hold as free (they are dropped first), so it is the most the
    scale can load: when even that is not `min_scale_growth` times the previous, loading it measures the same thing again."""
    by_name = {t["name"]: t for t in profile["tables"]}
    names = [d["name"] for d in rank["table_definitions"] if d["name"] in by_name]
    least = MIN_TABLE_ROWS if min_table_rows is None else max(int(min_table_rows), 1)
    _, rows = sizing(sb, rank, by_name, max_rows, fraction, least, row_bytes, tuple(getattr(sb, "realism", ())),
                     sb.free_bytes() + sum(held_bytes(sb, names).values()))
    grows = [rows[n] / previous[n] for n in rows if previous.get(n)]
    return (max(grows) if grows else math.inf), rows


def load_tables(sb, rank: dict, profile: dict, max_rows: int, fraction: float, log,
                on_event=lambda name, label, counts: None, only: set[str] | None = None, keep_rows: dict[str, int] | None = None,
                real_tables: dict[str, dict] | None = None, relations: dict | None = None,
                row_bytes: dict[str, float] | None = None, min_kept_share: float | None = None,
                min_table_rows: int | None = None, part_size_ratio: float | None = None,
                row_factor: float | None = None, memory_retries: int | None = None, _retried: bool = False) -> list[dict]:
    """`row_factor`: the load group's tables do not fit the memory budget together at their planned rows (take_group):
    each gets this share of them, and says so (`memory_scaled`). `memory_retries`: how many times a table whose load
    passed the server's memory limit (code 241) is loaded again, each time with less (MEMORY_RETRIES).

    `only`: rebuild just these tables (a fit round) and the tables that follow them. `keep_rows`: table -> the row
    count it was first loaded with, so a rebuilt table is the same size. `real_tables`: table -> the real catalog's
    sizes, for the table's fidelity grade. `relations`: relations.resolve(rank, profile), worked out here when not given.
    `row_bytes`: table -> bytes a row took on disk at a smaller scale; sizes the tables instead of the estimate.

    Every entry says whether the table was built (`ok`) and, when not, why (`error`). A table that holds no rows
    after its load is not built: a query on it measures nothing."""
    loaded = []
    realism = tuple(getattr(sb, "realism", ()))
    # Invariants between tables (relations.py): parents are loaded first, and a child's rows follow its parents' rows.
    if relations is None:
        relations = relations_mod.resolve({**rank, "engine": rank.get("engine") or getattr(sb, "engine", "")}, profile)
    tables = profile["tables"]
    if getattr(sb, "engine", "") == "sqlite" and relations["relations"]:
        from .sqlite_state import link_fixtures
        tables = link_fixtures(tables, rank, relations)
    by_name = {t["name"]: t for t in tables}
    placed = place_fixtures(tables)
    following: dict[str, list[dict]] = {}
    for rel in relations["relations"]:
        following.setdefault(rel["table"], []).append(rel)
    unenforced: dict[str, list[dict]] = {}
    for rel in relations["skipped"]:
        unenforced.setdefault(rel["table"], []).append(rel)
    if only is not None:
        only = relations_mod.descendants(relations["relations"], set(only))
    position = {d["name"]: i for i, d in enumerate(rank["table_definitions"])}
    definitions = {d["name"]: d for d in rank["table_definitions"]}
    not_built: dict[str, str] = {}

    row_bytes = row_bytes or {}
    min_kept_share = MIN_KEPT_SHARE if min_kept_share is None else float(min_kept_share)
    least = MIN_TABLE_ROWS if min_table_rows is None else max(int(min_table_rows), 1)
    order = [n for n in relations["order"] if n in definitions] + [n for n in definitions if n not in relations["order"]]
    order = [n for n in order if only is None or n in only]
    # the tables of the previous scale (or the copy a fit round rebuilds) are dropped before their new rows are written:
    # the disk they hold is free for this load. Counted as used, it made a larger scale barely larger than the smaller one
    old = held_bytes(sb, order)
    if hasattr(sb, "bound_memory"):
        sb.bound_memory("before the load")      # a server at its limit refuses even the disk query below
    # tables an earlier group left loaded for a later bench of the run (keep_released_tables): their disk counts as free
    # for the sizing, so every table gets the rows it would get were they dropped, and they are dropped when this load
    # needs that disk
    if getattr(sb, "releasable", None):
        sb.releasable = set(sb.releasable) - set(order)        # loaded again now: no longer kept for later
    spare_names = [n for n in sorted(getattr(sb, "releasable", None) or ()) if n not in order]
    spare = released_bytes(sb, spare_names)
    # the free disk is read once (a `df` in the container is a round trip of its own, a large part of loading a small table);
    # each table loaded after it is taken off as its size on disk
    disk_free = sb.free_bytes()
    written = 0
    factors, planned_now = sizing(sb, rank, by_name, max_rows, fraction, least, row_bytes, realism, disk_free + sum(old.values()) + spare)
    if spare_names:
        need = sum(r * (row_bytes.get(n) or estimated_row_bytes(by_name[n]["columns"], realism, by_name[n].get("fixtures"))) * copies_of(sb, rank, n)
                   for n, r in planned_now.items() if n in order)
        if need > DISK_SHARE * (disk_free + sum(old.values())):
            drop_released(sb, spare_names)
            log(f"{len(spare_names)} table(s) kept from earlier groups dropped: this load needs their disk")
            spare = 0
            disk_free = sb.free_bytes()
    cache = getattr(sb, "loaded", None)         # a kept sandbox (keep_sandbox): what is loaded from an earlier run
    for at, name in enumerate(order):
        definition = definitions[name]
        short = name.split(".")[-1]
        entry = {"name": name, "inferred": bool(definition.get("inferred")), "source": definition.get("source", ""), "ok": False, "error": "",
                 **({"inferred_from": definition["inferred_from"], "from_usage": bool(definition.get("from_usage"))}
                    if definition.get("inferred_from") else {})}
        key = None
        reader = getattr(sb, "unread_reader", None)
        if isinstance(cache, dict) and by_name.get(name) is not None:
            p0 = by_name[name]
            # which of its columns the run's statements name decides which are filled: part of what the table depends on
            named = None if reader is None else [reader.reads_all(name)] + sorted(c["name"] for c in p0.get("columns") or []
                                                                                if c["name"].lower() in reader.tokens)
            key = load_key(definition, p0, testdata.target_rows(sb, name, sandbox_rows(p0["rows"], capped_max_rows(sb, name, max_rows), fraction, least)),
                           factors.get(name, 1.0), row_factor, part_size_ratio, realism, (keep_rows or {}).get(name),
                           (real_tables or {}).get(name), [(cache.get(r["parent"]) or ("",))[0] for r in following.get(name) or []],
                           named, testdata.key_extra(sb))
            if only is None and (cache.get(name) or ("",))[0] != key:
                # saved test data: a version of this table with this key moved aside earlier (another size) comes back
                testdata.swap_in(sb, name, key, cache, definition)
            held = cache.get(name)
            if only is None and held is not None and held[0] == key and held[1].get("ok"):
                # loaded by an earlier bench of this run, or held by the saved test data this run's sandbox was copied
                # from (testdata.py), with the same definition, profile and rows: measured as it is
                saved = key not in getattr(sb, "_loaded_keys", set())
                entry = {**copy.deepcopy(held[1]), "reused_from_earlier_run": True}
                if saved:
                    # built by an earlier run: no load time in this one (load_s of that build kept apart)
                    entry.update(reused_from_saved=True, load_s=0.0, load_s_when_built=held[1].get("load_s"))
                testdata.adopt(sb, name, definition)
                sb.stripped = list(getattr(sb, "stripped", []) or []) + [f"{name}: {x}" for x in entry.get("stripped") or []]
                log(f"{name}: still loaded from " + ("the saved test data" if saved else "the earlier bench of this run")
                    + " (same definition, profile and rows): not loaded again")
                loaded.append(entry)
                on_event("table_loaded", f"{name}: {entry.get('rows', 0):,} rows (loaded before)",
                         {"fraction": fraction, "table": name, "ok": True, "rows": entry.get("rows", 0), "bytes_on_disk": entry.get("bytes_on_disk", 0),
                          "reduced": "reduced_from" in entry, "done": len(loaded), "total": len(rank["table_definitions"]), "reused": True,
                          **livescan.table_facts(entry, fraction)})
                continue
        try:
            real_rpm = ((real_tables or {}).get(name) or {}).get("rows_per_mark")
            if hasattr(sb, "scale_granularity") and real_rpm and (by_name.get(name) or {}).get("rows"):
                # granules scaled to production's, so re-keys and projections select as many marks as there
                planned = sandbox_rows(by_name[name]["rows"], capped_max_rows(sb, name, max_rows), fraction, least) * min(factors.get(name, 1.0), 1.0)
                definition = sb.scale_granularity(definition, real_rpm, planned / max(by_name[name]["rows"], 1))
            elif getattr(sb, "target_granules_per_part", 0) and hasattr(sb, "aim_granularity"):
                # nothing known of production's granules: enough granules a part for pruning to show (askflags precondition)
                real = (by_name.get(name) or {}).get("rows") or capped_max_rows(sb, name, max_rows)
                planned = sandbox_rows(real, capped_max_rows(sb, name, max_rows), fraction, least) * min(factors.get(name, 1.0), 1.0)
                definition = sb.aim_granularity(definition, planned, int(sb.target_granules_per_part))
            if only is None and key is not None:
                testdata.park(sb, name, cache)      # saved test data: the version held now is moved aside, not dropped
            stripped = sb.create_table(definition)
            if getattr(sb, "granularity_plan", {}).get(name):
                entry["granularity"] = sb.granularity_plan[name]
            if stripped:
                entry["stripped"] = stripped
            prof = by_name.get(name)
            if prof is None:
                # no profile describes it (a table only a later candidate reads, or one no agent was asked about): a
                # schema-only profile from its definition, so its statements read rows instead of an empty table
                try:
                    from .loopschema import DEFAULTS as LS_DEFAULTS, schema_profile
                    real = int(definition.get("rows") or 0)
                    prof = schema_profile(definition, {}, sb.engine, {**LS_DEFAULTS, "schema_rows": real or LS_DEFAULTS["schema_rows"]})
                    prof = prof if prof.get("columns") else None
                except Exception:       # noqa: BLE001 - left empty, as before
                    prof = None
                if prof is not None:
                    by_name[name] = prof
                    entry["profile_basis"] = "schema only (no data profile for this table)"
            if prof is None:
                entry["error"] = "no data profile for this table: left empty"
                not_built[name] = entry["error"]
                loaded.append(entry)
                continue
            types = sb.column_types(name)
            wanted = testdata.target_rows(sb, name, sandbox_rows(prof["rows"], capped_max_rows(sb, name, max_rows), fraction, least))
            entry.update(planned_rows=wanted, **({"disk_share": round(factors[name], 4)} if factors.get(name, 1.0) < 1 else {}))
            if (getattr(sb, "row_caps", None) or {}).get(name):
                entry["byte_capped"] = dict(sb.row_caps[name])
            copies = copies_of(sb, rank, name)
            shared = max(int(wanted * factors.get(name, 1.0)), min(wanted, 1000))
            free = max(disk_free - written, 0) + sum(old.get(n, 0) for n in order if n != name) + spare
            rows = fit_rows(shared, prof["columns"], free, copies, realism, prof.get("fixtures"), row_bytes.get(name))
            kept = False
            if keep_rows and keep_rows.get(name):
                # a whole load sized to rows settled before (an assist loading the scan's sizes) is not a disk cut; a
                # rebuild of some tables (only) keeps saying the cut its first load said
                kept = only is None and keep_rows[name] <= rows
                rows = min(keep_rows[name], rows) if only is None else keep_rows[name]
                entry["planned_rows"] = rows        # the rows an earlier load of the run settled on
            if rows < wanted and not kept:
                entry["reduced_from"] = wanted
                log(f"[yellow]{name}: {wanted:,} rows would not fit in the sandbox's free disk; generating {rows:,}[/yellow]")
            planned_here = rows
            if row_factor and row_factor < 1 and only is None and not (keep_rows and keep_rows.get(name)):
                rows = max(int(rows * row_factor), min(least, rows), 1)
            if hasattr(sb, "bound_memory"):
                # memory the server kept from the loads before (it does not give it back by itself): a restart when it is high
                event = sb.bound_memory(f"before {name}")
                if event:
                    entry.setdefault("server_restarts", []).append(event)
                    log(f"[yellow]server restarted before loading {name}: {event['why']}; RSS {event['resident_before'] / 1e6:,.0f} -> "
                        f"{event['resident_after'] / 1e6:,.0f} MB[/yellow]")
            started = time.monotonic()
            if hasattr(sb, "plan_time_ranges"):
                # parts that each hold one range of the table's time column, as real parts do (parts.py)
                shape = prof.get("part_shape") or {}
                filtered = set()
                for c in rank["candidates"]:
                    if name in c.get("tables", []) or short in c.get("tables", []):
                        filtered |= set(query_filters(c.get("baseline_sql") or "", name, set(types)))
                sb.plan_time_ranges(definition, types, filtered,
                                    shape.get("ratio") if shape.get("ratio") is not None else part_size_ratio or parts_mod.DEFAULT_RATIO,
                                    shape.get("basis") or ("profile" if shape.get("ratio") is not None else "setting" if part_size_ratio else "default"),
                                    prof.get("duplicate_share"))
            if hasattr(sb, "plan_parts"):
                real = (real_tables or {}).get(name) or {}
                # the real layout by age when the pull has parts per partition, else the real average, else the default
                sb.plan_parts(definition, real["parts"] / real["partitions"] if real.get("parts") and real.get("partitions") else None,
                              prof.get("duplicate_share"), **({"layout": real["layout"]} if real.get("layout") else {}))
            mine = relations_mod.row_order(following.get(name) or [])
            usable = [r for r in mine if r["parent"] not in not_built and hasattr(sb, "relation_maps")]
            shape = {c["name"]: c for c in prof["columns"]}
            prepared = sb.relation_maps(name, [{**r, "distribution": (shape.get(r["column"]) or {}).get("distribution")}
                                               for r in usable]) if usable else []
            applied = [p for p in prepared if p["total"] > 0]
            more = {"relations": applied} if applied else {}
            columns, left_out = unique_key_pins(definition, prof["columns"], prof.get("fixtures") or [])
            if left_out:
                entry["pins_left_out"] = left_out
            run_all = getattr(sb, "load", None) or (lambda _name, stmts: [sb.execute(x) for x in stmts])
            statements: list[str] = []
            # wide text columns no statement of the run reads: filler of the same length (ReadColumns, datagen.shaped_text)
            filled = reader.unread(sb, name, columns, prof.get("fixtures"), relations["relations"]) \
                if reader is not None and hasattr(sb, "full_width_sample") and {"sizes", "content"} <= set(realism) else []
            fill = {"filler": set(filled)} if filled else {}

            table_fixtures = prof.get("fixtures")

            def build(n: int) -> list[str]:
                statements[:] = testdata.at_clock(sb, sb.insert_statements(name, n, scaled_columns(columns, n, prof["rows"]), types,
                                                                           fixtures=table_fixtures, placed=placed, **more, **fill))
                return statements

            for degrade_round in range(LOAD_DEGRADE_ROUNDS + 1):
                try:
                    rows, attempts = _load_within_memory(sb, definition, name, rows, least, run_all, log, build,
                                                         MEMORY_RETRIES if memory_retries is None else max(int(memory_retries), 0))
                    break
                except QueryError as e:
                    # one column's values the server refuses: that column from its type alone, and the table once more
                    from . import loadfit
                    picked = [] if memory_error(e) or degrade_round == LOAD_DEGRADE_ROUNDS else \
                        [n for n in loadfit.suspects(str(e), columns, table_fixtures, types)
                         if n not in {d["column"] for d in entry.get("degraded_columns") or []}]
                    if not picked:
                        raise
                    columns, table_fixtures, replaced = loadfit.degrade(
                        columns, table_fixtures, picked, types, loadfit.partition_columns(definition.get("create_sql") or "", types))
                    if more.get("relations"):
                        # a relation sets the column from its parent's keys: it goes with the column's own values
                        more["relations"] = [p for p in more["relations"] if p["column"] not in picked]
                        applied[:] = more["relations"]
                    entry.setdefault("degraded_columns", []).extend({**r, "error": str(e)[:200]} for r in replaced)
                    log(f"[yellow]{name}: the load failed on {', '.join(picked[:6])} ({str(e)[:120]}); "
                        f"loading it again with {'that column' if len(picked) == 1 else 'those columns'} generated from the type alone[/yellow]")
                    sb.create_table(definition)
            if attempts:
                entry["memory_retries"] = attempts
            if filled:
                # what an insert costs is measured on rows of full content (writecost.measure): a sample of them, made apart
                width = estimated_row_bytes([c for c in columns if c["name"] in filled], ("sizes",))
                ws = writecost_settings(getattr(sb, "insert_settings", None))
                n_sample = max(min(rows, int(ws["insert_rows"]), int(ws["insert_sample_bytes"] / max(estimated_row_bytes(columns, ("sizes",)), 1))), 1)
                try:
                    sb.full_width_sample(name, testdata.at_clock(sb, sb.insert_statements(
                        name, n_sample, scaled_columns(columns, rows, prof["rows"]), types, fixtures=table_fixtures, placed=placed, **more)))
                    sample_note = f"a sample of {n_sample:,} rows with full content is kept for the insert-side measurements"
                except QueryError as e:
                    sample_note = f"no sample with full content could be made ({str(e)[:120]}): an insert side is measured on the filled rows"
                entry["filled_columns"] = {"columns": filled, "bytes_per_row": width,
                                           "basis": "no statement, variant, index, projection, key or relation of this run names them: "
                                                    "each row holds filler of the length the profile gives it, so the row is as wide "
                                                    "and every statement reads the same rows and bytes", "insert_sample": sample_note}
                log(f"{name}: {len(filled)} column(s) no statement reads ({', '.join(filled[:6])}{', …' if len(filled) > 6 else ''}; "
                    f"about {width:,} bytes a row) hold filler of their length; {sample_note}")
                sb.filled_columns[name] = set(filled)       # a measured statement that names one is recorded (filled_reads)
            if rows < planned_here:
                # the rows this table was measured at, and why: the memory, not the disk
                entry["memory_scaled"] = {"rows_planned": planned_here, "rows_loaded": rows,
                                          "basis": "the server's memory limit (code 241) on the load"
                                          if any(a["action"] == "fewer_rows" for a in attempts) else "the load group's planned memory"}
                log(f"[yellow]{name}: measured at {rows:,} rows instead of {planned_here:,}: memory[/yellow]")
            if hasattr(sb, "add_versions"):
                entry.update(sb.add_versions(definition, prof.get("duplicate_share")))
            entry.update(sb.finish_table(definition))
            stats = sb.table_stats(name)
            if real_tables and real_tables.get(name):
                entry["fidelity"] = fidelity.check_table(stats, real_tables[name])
            entry.update(ok=True, target_rows=rows, real_rows=prof["rows"], load_s=round(time.monotonic() - started, 1), **stats,
                         missing_columns=[c["name"] for c in prof["columns"] if c["name"] not in types])
            # what the generated rows were made to agree with, and how many rows break it (0 when it was applied)
            kept = []
            checks = sb.relation_check(name, applied) if applied else []
            for p, counted in zip(applied, checks):
                kept.append({**_public(p["relation"]), "enforced": True, **counted})
            kept += [{**_public(p["relation"]), "enforced": False, "reason": p.get("reason") or f"{p['relation']['parent']} holds no rows to follow"}
                     for p in prepared if p["total"] <= 0]
            kept += [{**_public(r), "enforced": False, "reason": f"{r['parent']} could not be built: {not_built[r['parent']][:160]}"}
                     for r in mine if r["parent"] in not_built]
            kept += [{**_public(r), "enforced": False, "reason": "this sandbox adapter does not apply relations"}
                     for r in mine if r["parent"] not in not_built and not hasattr(sb, "relation_maps")]
            kept += [{**_public(r), "enforced": False, "reason": r["reason"]} for r in unenforced.get(name) or []]
            if kept:
                entry["relations"] = kept
            if not stats.get("rows"):
                # an empty table is not a table to measure on: every query that reads it would "read nothing"
                # what is known, not a guess at why: the statements ran without an error and the table reports no rows
                entry.update(ok=False, statements_run=len(statements),
                             error=f"the load produced no rows: {len(statements)} generating statement(s) for "
                                   f"{rows:,} rows ran without an error from the server, and the server's row count of "
                                   f"{name} is 0")
                log(f"[red]could not build {name}:[/red] {entry['error']}")
            elif stats["rows"] < rows * min_kept_share:
                # a handful of rows where the profile asked for a table: what a query reads there says nothing about it
                entry.update(ok=False, rows_lost=rows - stats["rows"],
                             error=f"the load kept {stats['rows']:,} of {rows:,} generated rows: a unique constraint rejected the rest "
                                   "(the profile does not make the columns of a unique key distinct)")
                log(f"[red]could not build {name}:[/red] {entry['error']}")
            else:
                log(f"loaded {name}: {stats.get('rows', 0):,} rows, {stats.get('bytes_on_disk', 0) / 1e6:.0f} MB"
                    + (f", {stats['parts']} parts" if "parts" in stats else "")
                    + (f", {sum(1 for k in kept if k['enforced'])} relation(s) kept" if any(k["enforced"] for k in kept) else "")
                    + (f", {(getattr(sb, 'uncut', None) or {})[name]:,} partitions loaded in one insert, not cut into parts "
                       "([bench] max_cut_partitions)" if name in (getattr(sb, "uncut", None) or {}) else ""))
                if name in (getattr(sb, "uncut", None) or {}):
                    entry["uncut_partitions"] = sb.uncut[name]
                if stats["rows"] < rows * LOST_ROWS_NOTE:
                    entry["rows_lost"] = rows - stats["rows"]
                    log(f"[yellow]{name}: {rows - stats['rows']:,} of {rows:,} generated rows were dropped by a unique constraint[/yellow]")
        except (QueryError, ProfileError) as e:
            entry["error"] = str(e)[:600]
            log(f"[red]could not build {name}:[/red] {entry['error'][:200]}")
        except SandboxError as e:
            why = ""
            try:
                why = sb.revive() if hasattr(sb, "revive") else ""
            except SandboxError as again:
                raise again from e
            entry["error"] = f"the sandbox server stopped while loading this table ({why or e}); it was started again"
            entry["sandbox_restarted"] = True
            oom = "out of memory" in (why or "") or memory_error(e)
            tries = max(int(MEMORY_RETRIES if memory_retries is None else memory_retries), 1)
            if int(_retried) < (tries if oom else 1):
                # once more, alone: the host's memory may have come back (another container ended its load); when the server
                # ran out of memory, with half the rows each time (a table of wide text columns at the largest scale)
                factor = (row_factor or 1.0) * 0.5 if oom else row_factor      # halved again on each retry
                log(f"[yellow]{name}: the sandbox server stopped during the load ({why or e}); loading it once more"
                    + (f" with {factor:.0%} of its rows" if oom else "") + "[/yellow]")
                again = load_tables(sb, {**rank, "table_definitions": [definition]}, profile, max_rows, fraction, log, on_event,
                                    only={name} if only is not None else None, keep_rows=None if oom else keep_rows, real_tables=real_tables,
                                    relations=relations, row_bytes=row_bytes, min_kept_share=min_kept_share, min_table_rows=least,
                                    part_size_ratio=part_size_ratio, row_factor=factor, memory_retries=memory_retries,
                                    _retried=int(_retried) + 1)
                if again and again[0].get("ok"):
                    entry = {**again[0], "sandbox_restarted": True}
                    if oom:
                        ms = entry.get("memory_scaled") or {}
                        entry["memory_scaled"] = {**ms, "basis": "the server ran out of memory loading it: loaded again with fewer rows",
                                                  "row_factor": round(min(float(factor or 1.0), float(ms.get("row_factor") or 1.0)), 4)}
            if not entry.get("ok"):
                log(f"[red]could not build {name}:[/red] {entry['error'][:200]}")
        if not entry["ok"]:
            not_built[name] = entry["error"]
        if not entry.get("reused_from_earlier_run"):
            written += int(entry.get("bytes_on_disk") or 0)
        if isinstance(cache, dict):
            if entry.get("ok") and key is not None:
                cache[name] = (key, copy.deepcopy(entry))
                sb._loaded_here = set(getattr(sb, "_loaded_here", set())) | {name}
                sb._loaded_keys = set(getattr(sb, "_loaded_keys", set())) | {key}
            else:
                cache.pop(name, None)
        loaded.append(entry)
        on_event("table_loaded", f"{name}: {entry.get('rows', 0):,} rows" if entry["ok"] else f"{name}: not loaded",
                 {"fraction": fraction, "table": name, "ok": entry["ok"], "rows": entry.get("rows", 0),
                  "bytes_on_disk": entry.get("bytes_on_disk", 0), "reduced": "reduced_from" in entry,
                  "done": len(loaded), "total": len(rank["table_definitions"]), **livescan.table_facts(entry, fraction)})
    if hasattr(sb, "drop_relation_maps"):
        sb.drop_relation_maps()
    if getattr(sb, "engine", "") == "sqlite":
        # Keep the same links for write parameters, including cached tables and partial reloads.
        from .writes import bare
        links = getattr(sb, "_write_links", {}) if only is not None else {}
        links.update({bare(t["name"]): t.get("relations", []) for t in loaded})
        sb._write_links = links
    loaded.sort(key=lambda t: position.get(t["name"], len(position)))       # reported in the order the definitions are listed
    return loaded


MIN_FREE_DISK_BYTES = 4_000_000_000     # setting min_free_disk_bytes under [bench]: below it the run says the disk is low


def disk_check(sb, settings: dict, log) -> dict:
    """The disk the sandbox has before anything is loaded, and what was left behind by earlier runs: the sandboxes of
    killed runs removed on start (engines/base.reap_orphans), and the volumes no container uses (anyone's: counted, not
    removed). A disk below `min_free_disk_bytes` is said plainly: every table is then cut to what fits."""
    out = {"free_bytes": 0, "reaped": dict(getattr(sb, "reaped", {}) or {}), "dangling_volumes": 0}
    try:
        out["free_bytes"] = int(sb.free_bytes()) if hasattr(sb, "free_bytes") else 0
    except (QueryError, SandboxError):
        pass
    if getattr(sb, "runtime", None):
        try:
            from .engines.base import dangling_volumes
            out["dangling_volumes"] = dangling_volumes(sb.runtime)
        except (OSError, SandboxError):
            pass
    gone = out["reaped"]
    if gone.get("containers") or gone.get("volumes"):
        log(f"removed what killed runs left behind: {gone.get('containers', 0)} sandbox container(s), {gone.get('volumes', 0)} data volume(s)")
    floor = int(settings.get("min_free_disk_bytes") or MIN_FREE_DISK_BYTES)
    if out["free_bytes"] and out["free_bytes"] < floor:
        out["low"] = True
        log(f"[yellow]the sandbox's disk is low: {out['free_bytes'] / 1e9:.1f} GB free (under {floor / 1e9:.1f} GB); tables are cut to what fits"
            + (f". {out['dangling_volumes']} volume(s) on the host belong to no container (`{sb.runtime} volume ls -f dangling=true`; "
               "removing the ones that are yours frees their disk)" if out["dangling_volumes"] else "") + "[/yellow]")
    return out


LOAD_DEGRADE_ROUNDS = 2   # a load that fails on a column's values: columns generated from their type alone, up to this many times (loadfit)
MEMORY_RETRIES = 4        # setting memory_retries under [bench]: loads again after code 241 (restart, smaller blocks, then half the rows)


def memory_error(e: Exception) -> bool:
    text = str(e).lower()
    return "memory limit" in text or "memory_limit_exceeded" in text or "code: 241" in text


def _load_within_memory(sb, definition: dict, name: str, rows: int, least: int, run_all, log, build, retries: int) -> tuple[int, list[dict]]:
    """Load `rows` generated rows of a table; when the load passes the server's memory limit (code 241), load it again
    with less: first after the server gave back what it held (bound_memory: a restart), then with blocks a quarter the
    size and one cut at a time, then with half the rows each time, down to `least`. Returns (rows loaded, attempts)."""
    attempts: list[dict] = []
    saved = {k: getattr(sb, k) for k in ("insert_block_bytes", "copy_block_bytes", "load_workers") if hasattr(sb, k)}
    try:
        while True:
            try:
                run_all(name, build(rows))
                return rows, attempts
            except QueryError as e:
                if not memory_error(e) or len(attempts) >= retries or not hasattr(sb, "wait_idle"):
                    raise
                n = len(attempts)
                if hasattr(sb, "wait_idle"):
                    sb.wait_idle()
                if hasattr(sb, "wait_for_memory"):
                    sb.wait_for_memory()        # on a shared host the limit follows the host's free memory: wait for some back
                # every attempt starts on a server that gave back what the failed one left allocated (a failed load can
                # leave RSS at the limit, far above what the server tracks, and the next attempt then fails too)
                event = sb.bound_memory(f"{name}: code 241 on the load", force=True) if hasattr(sb, "bound_memory") else None
                if n == 0 and hasattr(sb, "bound_memory"):
                    attempts.append({"action": "restart", "rows": rows, **({"restart": event} if event else {})})
                elif n <= 1 and saved:
                    for k in ("insert_block_bytes", "copy_block_bytes"):
                        if k in saved:
                            setattr(sb, k, max(int(getattr(sb, k)) // 4, 1_000_000))
                    if "load_workers" in saved:
                        sb.load_workers = 1
                    attempts.append({"action": "smaller_blocks", "rows": rows, "insert_block_bytes": getattr(sb, "insert_block_bytes", None)})
                else:
                    if rows <= least:
                        raise
                    rows = max(rows // 2, least)
                    attempts.append({"action": "fewer_rows", "rows": rows})
                log(f"[yellow]{name}: the load passed the server's memory limit; loading it again ({attempts[-1]['action'].replace('_', ' ')}, "
                    f"{rows:,} rows)[/yellow]")
                sb.create_table(definition)
    finally:
        for k, v in saved.items():
            setattr(sb, k, v)


LOST_ROWS_NOTE = 0.9        # a table that keeps less than this share of its generated rows says how many it lost
# A table that keeps less than this share is not the table the profile describes, and is not built: a unique key
# whose columns the profile left constant keeps a row per key. Setting `min_kept_share` under [bench] in codecop.toml.
MIN_KEPT_SHARE = 0.05


def _public(rel: dict) -> dict:
    return {k: rel.get(k) for k in ("column", "parent", "parent_column", "same_as_parent", "source", "basis")}


def pct(ratio: float) -> str:
    """A share for a sentence: 0.3% stays 0.3%, never rounds to 0%."""
    value = ratio * 100
    if value == 0 or value >= 10:
        return f"{value:.0f}%"
    return f"{value:.1f}%" if value >= 0.1 else "under 0.1%"


def _count(n: float) -> str:
    for unit, size in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(n) >= size:
            return f"{n / size:.1f}{unit}"
    return f"{n:.0f}"


def _size(n: float) -> str:
    for unit, size in (("GB", 1e9), ("MB", 1e6), ("kB", 1e3)):
        if abs(n) >= size:
            return f"{n / size:.1f} {unit}"
    return f"{n:.0f} B"


def read_ratio(variant: float, baseline: float) -> float:
    """variant / baseline. A baseline of zero has no ratio: the same (1.0) when the variant is zero too, else worse without bound."""
    if baseline > 0:
        return variant / baseline
    return 1.0 if variant <= 0 else math.inf


def reads_text(base: Measurement, var: Measurement, floor_bytes: int = 0, floor_rows: int = 0, joiner: str = "and") -> str:
    """What the variant read against the baseline, as one clause.

    Shares ("17% of the rows and 23% of the bytes") only when both baselines are large enough for a share to mean
    something: above zero, above the engine's noise floor, and the share itself no more than MAX_SHARE_SHOWN. Otherwise
    the absolute figures of both, so a baseline that read nothing or two pages never yields a percentage."""
    if hasattr(base, "full_scan_rows") and hasattr(var, "full_scan_rows"):
        # SQLite counts full-scan steps only. Indexed lookups can return rows with zero steps.
        return (f"page accesses {base.pages:,} → {var.pages:,} ({_size(base.read_bytes)} → {_size(var.read_bytes)}), "
                f"full-scan steps {base.full_scan_rows:,} → {var.full_scan_rows:,}")
    rows, size = read_ratio(var.read_rows, base.read_rows), read_ratio(var.read_bytes, base.read_bytes)
    small = base.read_rows <= max(floor_rows, 0) or base.read_bytes <= max(floor_bytes, 0)
    if small or max(rows, size) > MAX_SHARE_SHOWN:
        return (f"reads {_count(var.read_rows)} rows {joiner} {_size(var.read_bytes)}; the baseline read "
                f"{_count(base.read_rows)} rows and {_size(base.read_bytes)}")
    def share(x):       # "0%" reads as a fault of the tool: nothing measurable was read
        return "almost none" if x == 0 else pct(x)
    return f"reads {share(rows)} of the rows {joiner} {share(size)} of the bytes"


def verdict(base: Measurement, var: Measurement, same_results: bool, compare_rows_only: bool = False,
            floor_bytes: int = 0, floor_rows: int = 0, *, match: bool | None | str = "unset", why: str = "",
            pages_decide: bool = False, empty_shown: bool = False, typical_empty: bool = False) -> tuple[str, str]:
    """`floor_*`: a baseline that reads no more than both is already cheap, so a smaller read is noise, not a win.

    `pages_decide`: on PostgreSQL the bytes are buffer pages touched, which is what a query pays for; rows scanned
    are a count of tuples the executor looked at and can rise while the work falls (a join order that visits more
    rows through an index instead of a few through repeated scans). There the pages decide and the rows are stated.

    `match`: whether the variant was shown to return the baseline's rows: True, False, or None when that could not be
    decided (`why` says why). Left out, it is read from the two measurements: the row counts when `compare_rows_only`,
    else the result hashes. A variant whose sameness was not shown is never a win and never rejected.

    `empty_shown`: this baseline returned no rows, and the variant was shown to return the same rows on another run of
    the same query that returns some (the heavy run, see combined_verdict); `match` is then that run's."""
    if not var.ok:
        return "failed", var.error[:300]
    if match == "unset":
        match = (var.result_rows == base.result_rows if compare_rows_only else var.result_hash == base.result_hash) if same_results else None
    if same_results and match is False:
        return "rejected", why or (f"row count differs: {base.result_rows} vs {var.result_rows}" if compare_rows_only
                                   else "results differ from the baseline")
    if base.read_bytes == 0 and base.read_rows == 0 and var.read_bytes == 0 and var.read_rows == 0 \
            and not getattr(base, "keys_examined", 0) and not getattr(var, "keys_examined", 0):
        return "no_change", "neither the baseline nor the variant read anything: the parameters match no rows"
    if hasattr(base, "keys_examined") and hasattr(var, "keys_examined"):
        # MongoDB (engines/mongodb.py): documents and index keys examined together decide; there is no bytes-read counter
        b, v = base.read_rows + base.keys_examined, var.read_rows + var.keys_examined
        ratio = read_ratio(v, b)
        reads = (f"examines {_count(v)} documents and index keys; the baseline examined {_count(b)}" if b <= floor_rows or ratio > MAX_SHARE_SHOWN
                 else f"examines {pct(ratio)} of the documents and index keys")
        if ratio <= WIN_RATIO and b <= floor_rows:
            return "no_change", f"the baseline already examines little: {b} documents and index keys"
        if ratio <= WIN_RATIO:
            if not same_results or match is None or ((base.result_rows == 0 or typical_empty) and not empty_shown):
                return "mixed", f"{reads}, but it was not shown to return the same documents: {why or 'not compared'}"
            return "win", reads
        return ("slower" if ratio >= WORSE_RATIO else "no_change"), reads
    bytes_ratio = read_ratio(var.read_bytes, base.read_bytes)
    rows_ratio = read_ratio(var.read_rows, base.read_rows)
    best, worst = min(bytes_ratio, rows_ratio), max(bytes_ratio, rows_ratio)
    reads = reads_text(base, var, floor_bytes, floor_rows)
    if pages_decide:
        if rows_ratio > WORSE_RATIO and bytes_ratio <= WIN_RATIO and " of the rows and " in reads:
            reads = f"touches {pct(bytes_ratio)} of the pages, while scanning {pct(rows_ratio)} of the rows"
        best = worst = bytes_ratio
    if best <= WIN_RATIO and base.read_bytes <= floor_bytes and base.read_rows <= floor_rows:
        if hasattr(base, "full_scan_rows"):
            return "no_change", f"the baseline already reads little ({base.pages:,} page accesses, {base.full_scan_rows:,} full-scan steps)"
        return "no_change", f"the baseline already reads little: {base.read_rows} rows, {base.read_bytes // 1024} kB"
    if best <= WIN_RATIO and worst <= WORSE_RATIO:
        # Reading less only counts as a win when the results were shown to be the same.
        less = reads.split(" and ")[0] if " of the rows and " in reads else reads
        if not same_results:
            return "mixed", f"{less}, but changes the results by design: not verified"
        if match is None:
            return "mixed", f"{less}, but it was not shown to return the same rows: {why or 'not compared'}"
        if (base.result_rows == 0 or typical_empty) and not empty_shown:
            return "mixed", f"{less}, but the baseline {'returned' if base.result_rows == 0 else 'found'} no rows: sameness not shown"
        return "win", reads
    # worse on both measures; or nothing reads less and one measure is more than ten times the baseline's
    # (a baseline of zero that became something is worse without bound)
    if best >= WORSE_RATIO or (best > WIN_RATIO and worst > MAX_SHARE_SHOWN):
        return "slower", reads
    if best <= WIN_RATIO:
        return "mixed", reads_text(base, var, floor_bytes, floor_rows, joiner="but")
    return "no_change", reads


def combined_verdict(typical: tuple[str, str], heavy: tuple[str, str] | None) -> tuple[str, str]:
    """The verdict of a variant measured on the typical run and on the heavy run of its query.

    Used when the typical run returns nothing (as production's typical run does): its sameness is shown on the heavy
    run, and each run says what was read. A run that fails or returns other rows decides; a variant that reads less on
    one run and more on the other is mixed; reading less on the typical run, and no more on the heavy one, is a win.
    Reading less on the heavy run alone is no change: the typical run gains nothing (winrules.heavy_only)."""
    if heavy is None:
        return typical
    (tv, tr), (hv, hr) = typical, heavy
    both = f"typical run: {tr}; heavy run: {hr}"
    for bad in ("failed", "rejected"):
        if bad in (tv, hv):
            return bad, f"heavy run: {hr}" if hv == bad else f"typical run: {tr}"
    verdicts = {tv, hv}
    if verdicts == {"slower"}:
        return "slower", both
    if "slower" in verdicts:
        return ("mixed", both) if verdicts & {"win", "mixed"} else ("slower", both)
    if "mixed" in verdicts:
        return "mixed", both
    if (tv, hv) == ("no_change", "win"):
        from .winrules import heavy_only
        return heavy_only(tr, hr)
    if "win" in verdicts:
        return "win", both
    return "no_change", both


GRADE_ORDER = {"close": 0, "near": 1, "off": 2, "unchecked": 3}
SPREAD_CAP = 1000.0         # a ratio further than this counts as this far in the fit's sum (an infinite one would hide every other)


def judge(before: dict[str, dict], after: dict[str, dict]) -> tuple[bool, str]:
    """Whether a fit round is kept: (kept, why).

    Undone when any run's grade got worse. Kept when a grade got better and none worse; with the same grades, kept when
    the ratios together moved towards production (the sum of how far each is from 1, on a log scale, fell). The
    worst single ratio used to decide, and that is often one no round can move (a heavy run production reads more rows
    for than the sandbox table holds): every round then stood or fell by the noise of that one measure."""
    worse = sorted(f for f in after if GRADE_ORDER.get(after[f]["grade"], 3) > GRADE_ORDER.get((before.get(f) or {}).get("grade"), 3))
    if worse:
        return False, f"grade worse for {', '.join(worse)}"
    better = sorted(f for f in after if GRADE_ORDER.get(after[f]["grade"], 3) < GRADE_ORDER.get((before.get(f) or {}).get("grade"), 3))
    if better:
        return True, f"grade better for {', '.join(better)}"

    def total(checks: dict[str, dict]) -> float:
        return sum(math.log(min(fidelity.spread(r), SPREAD_CAP)) for ch in checks.values() for r in ch["ratios"].values() if r is not None)

    b, a = total(before), total(after)
    return (a < b), f"same grades; distance to production {b:.2f} -> {a:.2f} (sum of log ratios)"


def fit_to_production(sb, rank: dict, profile: dict, production: dict[str, dict], reload, log, rounds: int,
                      heavy: dict | None = None) -> tuple[dict, list[dict]]:
    """Measure each baseline production knows, correct the fixtures, rebuild the tables that changed; up to `rounds` times.

    Returns the profile as corrected and the record of every round. A round whose correction makes the worst ratio
    worse is undone and the fitting stops: the profile before it stays.
    `heavy`: fidelity.heavy_runs' second result. Its heavy runs are fitted beside the typical ones, each towards its own
    target (the 99th percentile), and appear in the record under `<finding>~heavy`."""
    history: list[dict] = []
    production = {**production, **((heavy or {}).get("production") or {})}
    known = [c for c in list(rank["candidates"]) + list((heavy or {}).get("candidates") or []) if c["finding"] in production
             and not isinstance(c.get("write"), dict)]      # a write is never run outside its rolled-back transaction
    if not known:
        return profile, history

    def measure_all(using: dict) -> dict[str, dict]:
        return {c["finding"]: sb.measure(c["baseline_sql"], fidelity.params_of(c, using), 1).to_dict() for c in known}

    def moved(before: dict, after: dict, changes: list[dict]) -> set[str]:
        """Tables to rebuild: the changed ones, and every table holding a fixture whose rows moved (fixtures share the
        row numbers of a table between them, so changing one's share shifts the next one's slice)."""
        names = {ch["table"] for ch in changes}
        old, new = place_fixtures(before["tables"]), place_fixtures(after["tables"])
        shifted = {fid for fid in set(old) | set(new) if old.get(fid) != new.get(fid)}
        return names | {t["name"] for t in after["tables"] if any(str(f.get("id")) in shifted for f in t.get("fixtures") or [])}

    current = measure_all(profile)
    # Two levers, one per round: the fixtures (shares, sizes, own values), then the shape of time-ranged parts. A round
    # that moves both and is undone would lose the good one with the bad one; a round of one lever that is undone
    # leaves the next lever to try, and the fitting stops when no lever is left.
    levers = ["fixtures", "parts"]
    for n in range(rounds):
        grades = {f: fidelity.check(m, production[f])["grade"] for f, m in current.items()}
        if all(g == "close" for g in grades.values()):
            break
        changes: list[dict] = []
        while levers and not changes:
            corrected, changes = fidelity.corrections(known, current, production, profile, lever=levers[0])
            if not changes:
                levers.pop(0)
        if not changes:
            break
        lever = levers[0]
        started = time.monotonic()
        rebuilt = moved(profile, corrected, changes)
        failed = reload(corrected, rebuilt)
        if failed:
            # the reload could not rebuild a table (memory on a shared host): the round is undone and the fitting stops,
            # so the table is measured as it was before the round, not left unbuilt
            history.append({"round": n + 1, "lever": lever, "changes": changes, "kept": False,
                            "judged": f"could not rebuild {', '.join(sorted(failed))}", "seconds": round(time.monotonic() - started, 1)})
            log(f"fit round {n + 1} ({lever}): undone: could not rebuild {', '.join(sorted(failed))}; the fitting stops")
            reload(profile, rebuilt)
            break
        after = measure_all(corrected)
        before_checks = {f: fidelity.check(m, production[f]) for f, m in current.items()}
        after_checks = {f: fidelity.check(m, production[f]) for f, m in after.items()}
        better, why = judge(before_checks, after_checks)
        history.append({"round": n + 1, "lever": lever, "changes": changes, "kept": better, "judged": why,
                        "seconds": round(time.monotonic() - started, 1), "before": before_checks, "after": after_checks})
        log(f"fit round {n + 1} ({lever}): {len(changes)} change(s), " + ", ".join(
            f"{f} {history[-1]['before'][f]['grade']} -> {history[-1]['after'][f]['grade']}" for f in after) + ("" if better else f" (undone: {why})"))
        if not better:
            reload(profile, rebuilt)
            levers.pop(0)           # this lever made a grade worse: the next one, if any, gets the next round
            continue
        profile, current = corrected, after
    return profile, history


BY_DESIGN = "not compared: variant changes results by design"
ROWS_ONLY = "row count only (LIMIT without ORDER BY)"
ROWS = "rows, ignoring order"
TIES = ("rows before LIMIT, and the row count (the ORDER BY has ties, so which of the tied rows LIMIT keeps is not determined; "
        "an index changes which, not what the query means)")
NOT_REPEATABLE = ("not compared: the baseline returned different rows when it was run a second time, so its result is not "
                  "determined (a LIMIT, DISTINCT ON or any() without a total order inside the query, or a function that changes between runs)")
PLAN_DEPENDENT = ("not compared: the query text is the baseline's and the setup only adds an index or projection, which can not "
                  "change what a query returns; the rows differ, so the result depends on the plan (a LIMIT, DISTINCT ON or "
                  "any() without a total order inside the query)")
ORDER_DIFFERS = "rows before LIMIT and the row count match; the two ORDER BY clauses differ, so the rows LIMIT keeps were not compared"
COUNT_NOT_ENOUGH = ("not compared: a LIMIT without an outer ORDER BY, and the rows differ; a row count stands only for an access-path "
                    "change of a statement that orders nothing (an ORDER BY in a subquery or CTE decides which rows come back)")


def same_text(a: str, b: str) -> bool:
    return " ".join(a.split()).rstrip(";").strip() == " ".join(b.split()).rstrip(";").strip()


def access_path_only(setup_sql: list[str]) -> bool:
    """True when every setup statement only adds an index, a projection or statistics."""
    statements = [s for script in setup_sql for s in re.split(r";\s*(?=\S)", script.strip().rstrip(";")) if s.strip()]
    return bool(statements) and all(ACCESS_PATH_ONLY.match(s) for s in statements)


class Comparison:
    """Whether a variant returns the baseline's rows, for one candidate. Keeps what it learned about the baseline.

    Decided in two steps, because the variant's own statements need its setup and the baseline's need it gone:
    `with_setup` right after the variant was measured, `settle` after its setup was undone.

      equal hashes                         the same rows
      LIMIT without ORDER BY               only the row count can be compared (any rows may come back)
      ORDER BY ... LIMIT, hashes differ    the ordering may have ties: compare the rows before the LIMIT (the
                                           statement without its outermost ORDER BY / LIMIT / OFFSET) and the row
                                           count. Equal and the same ORDER BY: the same rows up to ties.
      still different                      run the baseline again. If it disagrees with itself, nothing can be
                                           compared. If the variant's text is the baseline's and its setup only adds
                                           an access path, the data did not change, so "results differ" is not said.
                                           Otherwise the results differ."""

    def __init__(self, sb, cand: dict, base: Measurement, params: dict):
        self.sb, self.cand, self.base, self.params = sb, cand, base, params
        self.baseline_sql = cand["baseline_sql"]
        self.limit = split_limit(self.baseline_sql)
        # no ORDER BY at all and a LIMIT anywhere, or an outermost LIMIT that nothing orders: any rows may come back
        self.rows_only = (bool(LIMIT_NO_ORDER.search(self.baseline_sql)) and not re.search(r"\bORDER\s+BY\b", self.baseline_sql, re.I)) \
            or (bool(self.limit) and not self.limit["has_order"])
        if getattr(sb, "engine", "") == "mongodb":
            from .engines.mongodb import limited_without_sort
            self.rows_only = limited_without_sort(self.baseline_sql)
        self.full: str | None | bool = False          # hash of the baseline before its LIMIT; False = not asked yet
        self.repeatable: bool | None = None

    def _hash(self, sql: str) -> str | None:
        try:
            return self.sb.result_hash(sql, self.params)
        except QueryError:
            return None

    def with_setup(self, variant: dict, m: Measurement) -> dict:
        """What has to be read while the variant's setup is still in place."""
        pending: dict = {}
        if not m.ok or not variant.get("same_results", True) or self.rows_only or m.result_hash == self.base.result_hash:
            return pending
        theirs = split_limit(variant.get("sql") or "")
        if self.limit and theirs and self.limit["has_order"] and m.result_rows == self.base.result_rows:
            pending["theirs"] = theirs
            pending["full"] = self._hash(theirs["sql"])
        return pending

    def settle(self, variant: dict, m: Measurement, pending: dict) -> tuple[bool | None, str]:
        """(match, compared): match is None when sameness could not be decided, and `compared` says why."""
        if not variant.get("same_results", True):
            return None, BY_DESIGN
        if not m.ok:
            return None, ""
        if self.rows_only:
            from .winrules import count_is_enough
            if m.result_hash == self.base.result_hash:
                return True, ROWS
            if not count_is_enough(self.baseline_sql, variant.get("sql")):
                return None, COUNT_NOT_ENOUGH       # a rewrite, or an ordered statement: the rows must match
            return m.result_rows == self.base.result_rows, ROWS_ONLY
        if m.result_hash == self.base.result_hash:
            return True, ROWS
        if pending.get("full"):
            if self.full is False:
                self.full = self._hash(self.limit["sql"])
            if self.full and self.full == pending["full"]:
                return (True, TIES) if pending["theirs"]["order_by"] == self.limit["order_by"] else (None, ORDER_DIFFERS)
        if self.repeatable is None:
            again = self._hash(self.baseline_sql)
            self.repeatable = again is None or again == self.base.result_hash
        if not self.repeatable:
            return None, NOT_REPEATABLE
        if same_text(variant.get("sql") or "", self.baseline_sql) and access_path_only(variant.get("setup_sql") or []):
            return None, PLAN_DEPENDENT
        return False, ROWS


def bench_candidate(sb, cand: dict, runs: int, log, on_event=lambda name, label, counts: None, production: dict | None = None,
                    table_rows: int = 0, heavy: dict | None = None, typical_empty: bool = False) -> dict:
    """`heavy`: {params, production} for this query's heavy run (the 99th percentile of production's runs), or
    {built: False, reason}. The heavy run is the baseline with other parameter values, measured once and graded on its
    own. The verdicts of the variants are those of the typical run, except when the typical run returns nothing (as
    production's typical run of the query does, fidelity.empty_runs): each variant is then measured on the heavy run as
    well, its sameness is shown there, and the verdict covers both runs (combined_verdict, `heavy` in the record)."""
    if isinstance(cand.get("write"), dict):
        # a write statement (writes.py): run inside a rolled-back transaction, its final state compared (writebench.py)
        from . import writebench
        return writebench.bench_write(sb, cand, runs, log, on_event, cand["write"].get("settings"),
                                      (getattr(sb, "floor_bytes", 0), getattr(sb, "floor_rows", 0)))
    params = cand.get("params") or {}
    if getattr(sb, "resource_cfg", None) and hasattr(sb, "thread_override"):
        # production's threads for this shape: memory and wall time follow the thread count
        sb.thread_override = max(int(round(float((production or {}).get("threads_avg") or 0))), 0) or None
    base = sb.measure(cand["baseline_sql"], params, runs)
    miss = None
    if not production and not heavy and not typical_empty:
        # a lookup that stopped at an early seeded row: judged where nothing matches, if that reads more (nomatch.py)
        from . import nomatch
        miss = nomatch.worse_run(sb, cand["baseline_sql"], params, cand.get("param_ops") or {}, base, runs)
    if miss:
        matched, matched_params = base, params
        base, params, typical_empty = miss["measurement"], miss["params"], True
        log(f"{cand['finding']}: where nothing matches it reads {base.read_rows:,} rows (matched: {matched.read_rows:,}): judged on that run")
    out = {"finding": cand["finding"], "baseline": base.to_dict(), "variants": []}
    if cand.get("reconstruction"):
        from .reconstruction import signature
        out["reconstruction"] = signature(cand)
    if miss:
        out["no_match_run"] = nomatch.evidence(miss, matched)
    if getattr(sb, "thread_override", None):
        out["threads_from"] = "production"
    compare = Comparison(sb, cand, base, params)
    heavy_base: Measurement | None = None
    if production:
        out["fidelity"] = fidelity.check(out["baseline"], production, table_rows)
        if base.ok:
            zero = out["fidelity"].get("zero_targets") or {}
            log(f"{cand['finding']} against production's {out['fidelity'].get('graded_against', 'mean')} run: {out['fidelity']['grade']} ("
                + ", ".join([f"{k} x{v:g}" for k, v in out["fidelity"]["ratios"].items() if v is not None]
                            + [f"{k}: production 0, sandbox {z['sandbox']:,}" for k, z in zero.items()]) + ")")
        if base.ok and heavy and heavy.get("params"):
            heavy_base = sb.measure(cand["baseline_sql"], heavy["params"], 1)
            m = heavy_base.to_dict()
            graded = fidelity.check(m, heavy["production"], table_rows)
            out["fidelity"]["heavy"] = {"built": True, "ok": bool(m.get("ok")), "grade": graded["grade"], "ratios": graded["ratios"],
                                        "production": graded["production"], "graded_against": heavy.get("basis") or "p99",
                                        "measured": {k: m.get(k) for k in ("read_rows", "read_bytes", "result_rows", "selected_parts", "selected_marks",
                                                                          "memory_bytes", "cpu_ms", "memory_kind")},
                                        **({"scale_bound": True} if graded.get("scale_bound") else {})}
            log(f"{cand['finding']} heavy run against production's 99th percentile: {graded['grade']} ("
                + ", ".join(f"{k} x{v:g}" for k, v in graded["ratios"].items() if v is not None) + ")")
        elif heavy and heavy.get("built") is False:
            out["fidelity"]["heavy"] = {"built": False, "reason": heavy.get("reason", "")}
    on_event("baseline", f"{cand['finding']} baseline {'measured' if base.ok else 'failed'}",
             {"finding": cand["finding"], "ok": base.ok, "read_rows": base.read_rows, "read_bytes": base.read_bytes,
              "duration_ms": round(base.duration_ms, 1), "variants": len(cand["variants"])})
    if not base.ok:
        log(f"{cand['finding']}: [red]baseline failed[/red] {base.error[:160]}")
        return out
    # the typical run returns nothing (or, an aggregate's one row, was made a run that finds nothing: fidelity.empty_runs):
    # sameness can only be shown on the heavy run, so every variant is measured there too
    # SQLite reports full-scan steps as read_rows. An indexed hit can have zero steps.
    sqlite = getattr(sb, "engine", "") == "sqlite"
    empty_scalar = False
    if sqlite and not production and not typical_empty and cand.get("tables") and base.result_rows == 1:
        from .sqlite_fixtures import empty_aggregate
        empty_scalar = empty_aggregate(sb, cand["baseline_sql"], params) is True
        if empty_scalar:
            out["baseline"]["matched_inputs"] = 0
    found_nothing = empty_scalar or base.result_rows == 0 or (base.read_rows == 0 and not typical_empty and not sqlite)
    if found_nothing and heavy_base is None and not miss:
        # values drawn column by column that meet on no row: sameness is shown on values from one row it can return
        from . import matchrow
        mp = matchrow.matched(sb, cand["baseline_sql"], params) if base.result_rows == 0 or empty_scalar else None
        source = "values from one row the statement returns"
        hb = sb.measure(cand["baseline_sql"], mp, 1) if mp else None
        if (hb is None or not hb.ok or hb.result_rows == 0) and not typical_empty:
            # values the generated rows hold for what each is compared with (an expression, a list of ids: rowvalues.py),
            # on any engine; an aggregate's one row of zeros read nothing, so a run that reads nothing counts as empty
            from .proofs import rowvalues
            try:
                rp, _ = rowvalues.bind(sb, cand["baseline_sql"], params, str((cand.get("tables") or [""])[0]).split(".")[-1],
                                       getattr(sb, "engine", "postgres"))
            except Exception:       # noqa: BLE001 -- no values drawn: the run stays as it was
                rp = params
            rb = sb.measure(cand["baseline_sql"], rp, 1) if rp != params else None
            if rb is not None and rb.ok and rb.result_rows > 0 and (rb.read_rows > 0 or sqlite):
                mp, hb, source = rp, rb, "values the generated rows hold"
        # A second scalar is not proof of a match either. Recheck the original filters.
        if empty_scalar and hb is not None and hb.ok and empty_aggregate(sb, cand["baseline_sql"], mp) is not False:
            hb = None
        if hb is not None and hb.ok and hb.result_rows > 0 and (hb.read_rows > 0 or base.result_rows == 0 or empty_scalar):
            heavy_base, heavy = hb, {"params": mp}
            out["matched_run"] = {"params_from": source, "result_rows": hb.result_rows,
                                  "read_rows": hb.read_rows, "read_bytes": hb.read_bytes, "params": {k: str(v)[:80] for k, v in mp.items()}}
            if sqlite:
                out["matched_run"]["pages"] = hb.pages
        elif base.result_rows == 0:
            from . import nomatchwhy
            because = nomatchwhy.why(sb, cand["baseline_sql"])
            if because:
                out["no_row_satisfies"] = because
    heavy_params = (heavy or {}).get("params") or {}
    if miss:
        heavy_base, heavy_params = matched, matched_params     # the matched run shows sameness, as a heavy run does
    empty = base.result_rows == 0 or typical_empty or empty_scalar
    two_runs = empty and heavy_base is not None and heavy_base.ok and heavy_base.result_rows > 0
    heavy_compare = Comparison(sb, cand, heavy_base, heavy_params) if two_runs else None
    if two_runs:
        out["variants_on"] = "typical and heavy run"
    # production's typical run returns rows and this one none, and no heavy run shows anything: the chosen values match no
    # row, so what any variant does here says nothing about the query (`parameters_match_no_rows`, blockers.py)
    wanted = (fidelity.target(production).get("rows_returned_per_run") or 0) if production else 0
    no_rows = base.result_rows == 0 and not typical_empty and wanted > 0 and not two_runs
    if no_rows:
        out["parameters_match_no_rows"] = {"production_rows_returned": wanted, "sandbox_rows_returned": 0, "read_rows": base.read_rows}
        log(f"{cand['finding']}: [yellow]could not be judged[/yellow]: the parameters match no rows (production's typical run returns "
            f"{wanted:,.0f})")
    if sqlite and not production and not typical_empty and not two_runs and cand.get("tables"):
        if base.result_rows == 0 or empty_scalar:
            # Keep the original measurement, but no claim of a cheap query (or a verified fix)
            # until a populated case has been exercised. An aggregate can return one row over zero inputs.
            no_rows = True
            out["parameters_match_no_rows"] = {"sandbox_rows_returned": base.result_rows, "matched_inputs": 0}
    pages = getattr(sb, "pages_decide", False)
    res_cfg = getattr(sb, "resource_cfg", None) if base.ok and not no_rows else None
    pooled: list[dict] = []         # every resource run the baseline had beside its variants
    cap_s = float(getattr(sb, "max_candidate_s", 0) or 0)          # `[bench] max_candidate_s`: 0 is no cap
    began_cand = time.monotonic()

    def lost_on_reads(m: Measurement, h: Measurement | None) -> bool:
        """The variant reads no less than its baseline (typical run, and the heavy one when measured), whatever its rows:
        its CPU and memory runs could not change a verdict, so they are not taken."""
        said = verdict(base, m, True, compare.rows_only, sb.floor_bytes, sb.floor_rows, match=True, pages_decide=pages)[0]
        if said in ("win", "mixed"):
            return False
        if h is not None and heavy_base is not None and heavy_base.ok:
            return verdict(heavy_base, h, True, compare.rows_only, sb.floor_bytes, sb.floor_rows, match=True,
                           pages_decide=pages)[0] not in ("win", "mixed")
        return True
    for i, v in enumerate(cand["variants"]):
        rec = {"index": i, "kind": v["kind"], "setup_error": "", "storage_delta_bytes": 0, "setup_s": 0.0,
               # a scenario's rule variant keeps its tags (scenario_bind.align reads the record against it)
               **{k: v[k] for k in ("scenario", "change", "rule") if v.get("scenario") and v.get(k)}}
        if cap_s and time.monotonic() - began_cand > cap_s:
            # the candidate used its time (`[bench] max_candidate_s`): the variants after it are not run, and said
            rec.update(verdict="untested", reason=f"not run: the candidate passed its time cap of {cap_s:g} s ([bench] max_candidate_s)",
                       measurement=None, cut="max_candidate_s")
            out["variants"].append(rec)
            out.setdefault("cut", {"setting": "max_candidate_s", "limit_s": cap_s, "variants_not_run": 0})["variants_not_run"] += 1
            log(f"{cand['finding']} variant {i + 1} ({v['kind']}): not run (time cap {cap_s:g} s, setting max_candidate_s in the bench table of codecop.toml)")
            continue
        before = sb.storage_bytes(cand["tables"], [])
        started = time.monotonic()
        notes: list[str] = []
        try:
            done = sb.apply_setup(v.get("setup_sql") or []) if not v.get("held_back") else []
            notes = list(done) if isinstance(done, list) else []
        except QueryError as e:
            rec["setup_error"] = str(e)[:500]
        rec["setup_s"] = round(time.monotonic() - started, 1)
        if notes:
            rec["setup_notes"] = notes          # what the sandbox had to add for the setup to run (a table setting)
        m = hm = None
        pending: dict = {}
        heavy_pending: dict = {}
        res_runs: dict = {}            # the resource runs of this variant (resources.py): taken while its setup is there
        if v.get("held_back"):
            # found before the sandbox was built (definitions.complete): it reads a column no definition has
            rec.update(verdict="failed", reason=f"not run: {v['held_back'].get('detail', '')[:300]}", measurement=None,
                       held_back=v["held_back"].get("reason"))
        elif rec["setup_error"]:
            rec.update(verdict="failed", reason=f"setup failed: {rec['setup_error'][:240]}", measurement=None)
        else:
            m = sb.measure(v["sql"], params, runs)
            rec["storage_delta_bytes"] = sb.storage_bytes(cand["tables"], v.get("setup_sql") or []) - before
            pending = compare.with_setup(v, m)
            if heavy_compare is not None:
                hm = sb.measure(v["sql"], heavy_params, 1)
                heavy_pending = heavy_compare.with_setup(v, hm)
            if res_cfg and m.ok and lost_on_reads(m, hm):
                rec["resources"] = {"skipped": "reads_no_less", "detail": "reads no less than its baseline: CPU and memory runs not taken"}
            elif res_cfg and m.ok and v.get("setup_sql"):
                # the baseline must not see the setup: the variant's runs now, the baseline's right after the undo
                res_runs = _resource_runs_with_setup(sb, v, m, base, params, heavy_base, heavy_params, res_cfg, log, cand["finding"])
        note = ""
        if m is not None and m.ok and v.get("kind") == "projection" and hasattr(sb, "projection_note"):
            try:
                note = sb.projection_note(m, v.get("setup_sql") or [])   # read while the projection is still there
            except (QueryError, SandboxError):
                note = ""
        sb.undo_setup(v.get("setup_sql") or [])
        if m is not None:
            match, compared = compare.settle(v, m, pending)
            why = compared.removeprefix("not compared: ") if match is None else ""
            if heavy_compare is not None and hm is not None:
                hmatch, hcompared = heavy_compare.settle(v, hm, heavy_pending)
                hwhy = hcompared.removeprefix("not compared: ") if hmatch is None else ""
                heavy_said = verdict(heavy_base, hm, v.get("same_results", True), heavy_compare.rows_only, sb.floor_bytes, sb.floor_rows,
                                     match=hmatch, why=hwhy, pages_decide=pages)
                # the typical run returned nothing, so it shows no sameness of its own: the heavy run's stands for it,
                # unless the typical run already returned other rows
                shown = hmatch if match is not False else False
                typical_said = verdict(base, m, v.get("same_results", True), compare.rows_only, sb.floor_bytes, sb.floor_rows,
                                       match=shown, why=hwhy if shown is None else why, pages_decide=pages, empty_shown=shown is True,
                                       typical_empty=typical_empty)
                rec["typical"] = {"verdict": typical_said[0], "reason": typical_said[1]}
                rec["heavy"] = {"verdict": heavy_said[0], "reason": heavy_said[1], "compared": hcompared,
                                "results_match": hmatch if hm.ok else None, "measurement": hm.to_dict()}
                rec["verdict"], rec["reason"] = combined_verdict(typical_said, heavy_said)
                if match is not False:
                    match, compared = hmatch, f"on the heavy run: {hcompared}"
            else:
                rec["verdict"], rec["reason"] = verdict(base, m, v.get("same_results", True), compare.rows_only, sb.floor_bytes, sb.floor_rows,
                                                        match=match, why=why, pages_decide=pages, typical_empty=typical_empty)
            if no_rows and rec["verdict"] != "failed":
                # measured, and said, but not a verdict on the query: its run here finds nothing that production's finds
                rec["measured_verdict"] = rec["verdict"]
                rec["verdict"] = "untested"
                detail = f" (production's typical run returns {wanted:,.0f}, this one none)" if wanted else ""
                rec["reason"] = f"could not be judged: the parameters match no rows{detail}; measured: {rec['reason']}"
            if note:
                rec["projection_note"] = note
                if rec["verdict"] in ("slower", "no_change", "mixed"):
                    rec["reason"] = f"{rec['reason']} ({note})"
            rec["compared"] = compared
            # what was measured, as opposed to `same_results`, which is what the variant claims
            rec["results_match"] = match if m.ok else None
            rec["measurement"] = m.to_dict()
            if res_cfg and m.ok and not (rec.get("resources") or {}).get("skipped"):
                _resource_profile(sb, cand, v, rec, base, hm, params, heavy_base, heavy_params, res_cfg, res_runs, pooled, log)
        out["variants"].append(rec)
        log(f"{cand['finding']} variant {i + 1} ({v['kind']}): {rec['verdict']}: {rec['reason'][:240]}")
        m = rec.get("measurement") or {}
        on_event("variant", f"{cand['finding']} {v['kind']}: {rec['verdict']}",
                 {"finding": cand["finding"], "index": i, "kind": v["kind"], "verdict": rec["verdict"],
                  "read_rows": m.get("read_rows"), "read_bytes": m.get("read_bytes"),
                  "duration_ms": round(m["duration_ms"], 1) if isinstance(m.get("duration_ms"), (int, float)) else None,
                  "results_match": rec.get("results_match")})
    if pooled:
        out["baseline"].update(resources_mod.baseline_fields(pooled, out["baseline"].get("cpu_kind") or ""))
        out["baseline"]["noisy"] = resources_mod.noisy(sb)
    return out


def _resource_runs_with_setup(sb, v: dict, m: Measurement, base: Measurement, params: dict, heavy_base: Measurement | None,
                              heavy_params: dict, cfg: dict, log, finding: str) -> dict:
    """The variant's resource runs while its setup is in place (the typical run, and the heavy one when it was built)."""
    try:
        n = resources_mod.runs_for(cfg, base.duration_ms, m.duration_ms)
        got = {"n": n, "var": resources_mod.alone(sb, v["sql"], params, n)}
        if heavy_base is not None and heavy_base.ok and heavy_params:
            got["heavy_var"] = resources_mod.alone(sb, v["sql"], heavy_params, n)
        return got
    except QueryError as e:
        log(f"{finding} {v['kind']}: resource runs failed: {str(e)[:160]}")
        return {"error": str(e)[:300]}


def _resource_profile(sb, cand: dict, v: dict, rec: dict, base: Measurement, hm: Measurement | None, params: dict,
                      heavy_base: Measurement | None, heavy_params: dict, cfg: dict, runs: dict, pooled: list[dict], log) -> None:
    """rec["resources"]: the variant's CPU, memory, time, spill and result size against its baseline (resources.py), on the
    typical run and, when it was built, the heavy run, and whether either takes a read-side win away (`judged`)."""
    if runs.get("error"):
        rec["resources"] = {"error": runs["error"]}
        return
    is_noisy = resources_mod.noisy(sb)
    m = rec["measurement"]
    try:
        heavy_ok = heavy_base is not None and heavy_base.ok and bool(heavy_params)
        if v.get("setup_sql"):
            n = runs["n"]
            base_runs, var_runs = resources_mod.alone(sb, cand["baseline_sql"], params, n), runs["var"]
            heavy_pair = (resources_mod.alone(sb, cand["baseline_sql"], heavy_params, n), runs.get("heavy_var") or []) if heavy_ok else None
        else:
            n = resources_mod.runs_for(cfg, base.duration_ms, float(m.get("duration_ms") or 0))
            base_runs, var_runs = resources_mod.interleaved(sb, cand["baseline_sql"], v["sql"], params, n)
            heavy_pair = resources_mod.interleaved(sb, cand["baseline_sql"], v["sql"], heavy_params, n) if heavy_ok else None
    except QueryError as e:
        log(f"{cand['finding']} {v['kind']}: resource runs failed: {str(e)[:160]}")
        rec["resources"] = {"error": str(e)[:300]}
        return
    pooled.extend(base_runs)
    interleave = not v.get("setup_sql")
    res = resources_mod.profile(base_runs, var_runs, base.to_dict(), m, interleave=interleave, is_noisy=is_noisy)
    if heavy_pair is not None:
        res["heavy"] = resources_mod.profile(heavy_pair[0], heavy_pair[1], heavy_base.to_dict(), hm.to_dict() if hm is not None else {},
                                             interleave=interleave, is_noisy=is_noisy)
    res["judged"] = resources_mod.judge(res, cfg)
    said = resources_mod.fact(res, cfg) if rec.get("verdict") == "no_change" else ""
    if said:
        res["fact"] = said
    rec["resources"] = res
    m.update(resources_mod.baseline_fields(var_runs, m.get("cpu_kind") or ""))
    m["noisy"] = is_noisy
    cpu, mem = res.get("cpu") or {}, res.get("memory") or {}
    log(f"{cand['finding']} {v['kind']}: resources over {res['runs']} {'interleaved ' if interleave else ''}runs: "
        + ", ".join(f"{k} x{r['ratio']:g} (x{r['low']:g} to x{r['high']:g})" for k, r in (("cpu", cpu), ("memory", mem))
                    if r and r.get("ratio") is not None)
        + (" (beside other containers: CPU not judged)" if is_noisy else ""))


def run(rank: dict, profile: dict, *, max_rows: int = 2_000_000, scales: tuple[float, ...] = (0.1, 1.0), runs: int = 3,
        runtime: str | None = None, log=lambda msg: None, on_event=lambda name, label, counts: None,
        realism: tuple = REALISM, production: dict[str, dict] | None = None, real_tables: dict[str, dict] | None = None,
        fit_rounds: int = 1, sandbox: dict | None = None, settings: dict | None = None, blocker_settings: dict | None = None,
        after_scale=None, on_checkpoint=None, production_settings: dict | None = None, statement_docs: list | None = None,
        before_load=None, deadline=None, on_budget=None, heat: dict[str, float] | None = None,
        row_bytes: dict[str, float] | None = None) -> dict:
    """`deadline` (benchorder.Deadline): the scan's time budget. When it is reached, `on_budget(partial)` gets the result so far
    (the candidates not measured yet recorded as "not measured yet: time budget"); then the run goes on (mode "continue") or
    ends there with those records (mode "stop", the result `partial`, for `codecop scan --continue`). `heat`: finding -> heat
    score; load groups and the candidates in them are measured hottest first (benchorder.py). `row_bytes`: table -> bytes
    a row took in an earlier pass of the scan (its first look), so a proof that measures the largest scale only sizes it
    as a run of every scale would (each scale sizes the next by what a row really took).

    `on_checkpoint(partial)`: called after each load group with the result so far (`partial: true`), so a run lost
    later keeps what it measured (the CLI writes it to bench.json).

    `on_event(name, label, counts)` reports each table, baseline and verdict as it lands (labels and numbers only).

    `production`: finding -> what the real query log says per run (rows_read_per_run, bytes_read_per_run,
    rows_returned_per_run), for the fidelity grade and the fit. `real_tables`: table -> real catalog sizes.
    `sandbox`: the version to run, as engines.sandbox_plan or Engine.resolve_version returns it. Left out, the
    version rank.json names is resolved here: a repository that targets a server older than the sandbox's own SQL
    supports is benchmarked on the nearest supported one, and the result says so (`engine_version_note`).
    `settings`: the `[bench]` table of codecop.toml (max_relation_parents). `blocker_settings`: its `[blockers]` table.
    `after_scale(sb, tables, profile, fraction, findings=...)`: the group benchmark (groupbench.py), called for each
    load group of each scale once its candidates ran, while that group's tables are still loaded (`tables`: those
    tables; `findings`: the candidates of that load group); the lists it returns are joined as the scale's `groups`.
    The load groups themselves are recorded as the scale's `load_groups` when there is more than one.
    `statement_docs`: what else the run sends besides the candidates (the plans of groups, loops and the advisor): the
    columns they name are read too (ReadColumns, `[bench] fill_unread_columns`).

    The result's `summary` counts, at the largest scale, the candidates whose baseline ran (`benchmarked`), those
    whose tables could not be built (`not_benchmarked`) and those whose baseline the server refused (`baseline_failed`).
    A candidate one of whose tables was not built is never measured: it is recorded with `not_benchmarked` and the
    build error, so an empty table can not pass for "the baseline read nothing"."""
    started = time.monotonic()
    benchorder.HEAT = dict(heat or {})        # the hooks take their items hottest first too
    timer = PhaseTimer()
    production = production or {}
    settings = settings or {}
    engine = engines.get(rank["engine"])
    plan = sandbox or engine.resolve_version(rank.get("engine_version_requested") or rank.get("engine_version"),
                                             rank.get("engine_version_source") or "")
    version = plan.get("version") or rank["engine_version"]
    result = {
        "schema_version": 1, "tool_version": __version__,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "engine": rank["engine"], "engine_version": version,
        # what the repository targets, where that came from, and why another version ran (empty when the same one did)
        "engine_version_requested": plan.get("requested") or "", "engine_version_source": plan.get("source") or "",
        "engine_version_note": plan.get("note") or "", "sandbox_image": plan.get("image") or "",
        "evidence_tier": "profile-based synthetic",
        "max_rows": max_rows, "runs": runs, "scales": [],
        "limits": list(engine.limits),
        "realism": list(realism),
    }
    if plan.get("note"):
        if sandbox is None:             # a caller that resolved the version has said it already
            log(f"[yellow]{plan['note']}[/yellow]")
        result["limits"].insert(0, plan["note"][0].upper() + plan["note"][1:] + ".")
    if "physical" in realism and rank["engine"] == "clickhouse":
        result["limits"] = [x for x in result["limits"] if not x.startswith("Measured right after loading")] + [
            "Tables are merged to the real number of parts per partition: by the partition's age when the real catalog has parts per "
            "partition (many small parts in the newest partitions), else the table's average (4 without a real catalog), at most "
            f"{int(settings.get('max_parts_per_partition') or 12)} in one partition, and then kept as they are; "
            "a deduplicating table gets duplicate versions for the profile's share of its rows (10% when the profile does not say).",
            "When a table's partition key (or its sorting key and a query's filter) depends on a time column, each part holds one contiguous "
            "range of that column, as parts written over time do: the oldest part of a partition covers the most time and each newer one "
            f"{float(settings.get('part_size_ratio') or parts_mod.DEFAULT_RATIO):g} times the one before (a stated shape: the real rows per part are "
            "not pulled), and a newer version of a row is in the next newer part. The fit may change that ratio towards production's parts selected."]
    heavy: dict | None = None
    if "fit" in realism and production and fit_rounds > 0:
        # a query whose 99th-percentile run is far from its median run gets a second run with rows of its own (fidelity.py)
        profile, heavy = fidelity.heavy_runs(rank["candidates"], production, profile)
        result["heavy_runs"] = heavy["notes"]
        built = [n["finding"] for n in heavy["notes"] if n["built"]]
        if built:
            log(f"{len(built)} baseline(s) get a heavy run beside the typical one (production's 99th percentile): {', '.join(built)}")
    # the tenant column from usage, and a large tenant's curve at the largest scale (tenantcurve.py)
    from . import tenantcurve
    tenant_choice = tenantcurve.choose_carried(rank, profile, tenantcurve.cfg_of(settings)) \
        if tenantcurve.cfg_of(settings)["tenant_curve"] else {"column": None, "why": "off (setting tenant_curve)"}
    tenant_state: dict = {}
    result["large_tenant"] = {"choice": tenant_choice, "counts": tenant_state, "sizes": tenantcurve.sizes_of(tenantcurve.cfg_of(settings))}
    log(f"large tenant: column {tenant_choice['column']} ({tenant_choice['statements']} statements on {tenant_choice['tables']} tables)"
        if tenant_choice.get("column") else f"large tenant: no column ({tenant_choice.get('why')})")
    related = relations_mod.resolve(rank, profile)
    measured_row_bytes: dict[str, float] = dict(row_bytes or {})
    from .engines import base as engines_base
    engines_base.set_limits(settings.get("sandbox_cpus"), settings.get("sandbox_memory"), settings.get("sandbox_blkio_weight"),
                            settings.get("sandbox_write_bps"))
    from .engines import clickhouse_server
    clickhouse_server.set_server(settings)      # the ClickHouse server's memory cap, limit and caches (clickhouse_server.py)
    t_sb = time.monotonic()
    with sandbox_of(engine, version, runtime) as sb:
        timer.add("sandbox_start", time.monotonic() - t_sb)
        sb.__dict__.pop("_activity", None)     # a kept sandbox: this run's statements only (timing.statements)
        sb.__dict__.pop("filled_reads", None)
        sb.stripped = []                    # what this run's tables left out (a kept sandbox carried the last run's)
        sb.realism = tuple(realism)
        if settings.get("max_relation_parents") and hasattr(sb, "max_relation_parents"):
            sb.max_relation_parents = int(settings["max_relation_parents"])
        if settings.get("max_parts_per_partition") and hasattr(sb, "max_parts_per_partition"):
            sb.max_parts_per_partition = max(int(settings["max_parts_per_partition"]), 1)
        # test data that can show pruning (datagen.place_fixtures): the fixtures' rows together, at most this share
        datagen.FIXTURES_MAX_SHARE = min(max(float(settings.get("fixtures_max_share") or 0.5), 0.01), 0.99)
        from . import loadfit       # partition-key columns generated from the type or schema alone: this many combinations
        loadfit.PARTITION_KEY_DISTINCT = max(int(settings.get("partition_key_distinct") or loadfit.PARTITION_KEY_DISTINCT), 1)
        if hasattr(sb, "aim_granularity"):
            got = settings.get("target_granules_per_part")      # default 8: several granules a part, so pruning can show; 0 = off
            sb.target_granules_per_part = max(int(8 if got is None else got), 0)
        if settings.get("min_index_granularity") and hasattr(sb, "min_granularity"):
            sb.min_granularity = max(int(settings["min_index_granularity"]), 1)     # scaled granules
        if settings.get("insert_block_bytes") and hasattr(sb, "insert_block_bytes"):
            sb.insert_block_bytes = max(int(settings["insert_block_bytes"]), 1_000_000)
        if settings.get("load_memory_share") and hasattr(sb, "load_memory_share"):
            sb.load_memory_share = min(max(float(settings["load_memory_share"]), 0.05), 0.95)
        if settings.get("copy_block_bytes") and hasattr(sb, "copy_block_bytes"):
            sb.copy_block_bytes = max(int(settings["copy_block_bytes"]), 1_000_000)
        if hasattr(sb, "persistent"):
            # PostgreSQL: one psql process for the run instead of one `podman exec` per script (`[bench] pg_persistent_session`)
            sb.persistent = settings.get("pg_persistent_session") is not False
        if settings.get("max_cut_partitions") is not None and hasattr(sb, "max_cut_partitions"):
            sb.max_cut_partitions = max(int(settings["max_cut_partitions"]), 0)       # 0: always cut
        if settings.get("load_workers") and hasattr(sb, "load_workers"):
            sb.load_workers = max(int(settings["load_workers"]), 1)
        if hasattr(sb, "time_plan"):
            # ClickHouse, parts cut by time: "copy" (generate to a table sorted by time, copy each range out) or "direct"
            # (each range generated from its row numbers; the same rows, no copy; engines/clickhouse._load_time_ranged_direct)
            sb.ranged_load = str(settings.get("ranged_load") or RANGED_LOAD)
        if settings.get("restart_rss_share") is not None and hasattr(sb, "restart_rss_share"):
            sb.restart_rss_share = min(max(float(settings["restart_rss_share"]), 0.05), 1.0)
        if settings.get("restart_rss_growth_bytes") is not None and hasattr(sb, "restart_rss_growth"):
            sb.restart_rss_growth = max(int(settings["restart_rss_growth_bytes"]), 0)
        if settings.get("wait_for_memory_s") is not None and hasattr(sb, "wait_memory_s"):
            sb.wait_memory_s = max(float(settings["wait_for_memory_s"]), 0.0)
        if settings.get("wait_for_memory_bytes") is not None and hasattr(sb, "wait_memory_bytes"):
            sb.wait_memory_bytes = max(int(settings["wait_for_memory_bytes"]), 0)
        # one candidate's baseline and variants get at most this long; the variants after it are not run and said
        # (`[bench] max_candidate_s`, 0 for no cap)
        sb.max_candidate_s = float(settings["max_candidate_s"]) if settings.get("max_candidate_s") is not None else MAX_CANDIDATE_S
        # wide columns no statement of the run reads hold filler of their length (ReadColumns; ClickHouse, default on)
        sb.insert_settings = settings
        sb.unread_reader = ReadColumns(statement_texts(rank.get("candidates"), (heavy or {}).get("candidates"), profile.get("param_overrides"),
                                                       statement_docs),
                                       int(settings.get("fill_unread_min_bytes") or FILL_UNREAD_MIN_BYTES)) \
            if settings.get("fill_unread_columns") is not False and hasattr(sb, "full_width_sample") else None
        def read_columns(rank_now: dict):
            return ReadColumns(statement_texts(rank_now.get("candidates"), (heavy or {}).get("candidates"), profile.get("param_overrides"),
                                               statement_docs),
                               int(settings.get("fill_unread_min_bytes") or FILL_UNREAD_MIN_BYTES))
        if sb.unread_reader is not None:
            result["filled_columns_rule"] = (
                "Wide text columns that no statement, variant, index, projection, key or relation of the run names hold filler "
                "of the length the profile gives each row (setting fill_unread_columns): rows are as wide, so granules, parts, "
                "rows and bytes read are the same; disk use is smaller and insert sides are measured on a sample with full content.")
        result["memory"] = {"fresh_resident_bytes": int(getattr(sb, "fresh_resident", 0) or 0), "neighbours": []}
        result["disk"] = disk_check(sb, settings, log)
        if settings.get("statement_timeout_s") and hasattr(sb, "set_statement_timeout"):
            sb.set_statement_timeout(float(settings["statement_timeout_s"]))
        result["statement_timeout_s"] = float(getattr(sb, "statement_timeout_s", 0) or 0)
        # the resource profile of every variant against its baseline (resources.py): threads pinned, work_mem as production's
        res_cfg = resources_mod.settings_of(settings)
        if res_cfg["resources"] and hasattr(sb, "sample"):
            sb.resource_cfg = res_cfg
            result["resources"] = {**resources_mod.configure(sb, res_cfg, production_settings),
                                   "limits": {k: res_cfg[k] for k in ("memory_trade_off_ratio", "memory_trade_off_min_bytes",
                                                                       "cpu_trade_off_ratio", "cpu_trade_off_min_ms")}}
        else:
            sb.resource_cfg = None
            if hasattr(sb, "resource_threads") and not res_cfg["resources"]:
                sb.resource_threads = None          # off: the runs keep the server's own thread count, as before
        # the byte budget per table and per scale (sizecap.py): wide tables get fewer rows, at every scale by the same factor
        from . import sizecap
        prof_by_name = {t["name"]: t for t in profile.get("tables") or []}
        cap_names = {d["name"] for d in rank["table_definitions"] if d["name"] in prof_by_name}
        sb.row_caps = sizecap.caps({n: prof_by_name[n] for n in cap_names}, max_rows, max(scales) if scales else 1.0,
                                   {n: estimated_row_bytes(prof_by_name[n].get("columns") or [], tuple(realism), prof_by_name[n].get("fixtures"))
                                    for n in cap_names}, settings)
        if sb.row_caps:
            result["byte_caps"] = {"settings": sizecap.settings_of(settings), "tables": sb.row_caps}
            for n, cap in sorted(sb.row_caps.items()):
                log(f"[yellow]{sizecap.note(n, cap)}[/yellow]")
        ratio_setting = float(settings["part_size_ratio"]) if settings.get("part_size_ratio") is not None else None
        growth = float(settings.get("min_scale_growth") or MIN_SCALE_GROWTH)
        previous_rows: dict[str, int] = {}
        fit_extra: dict[str, int] = {}          # finding -> scales its load group skipped: fit rounds it gets at the largest
        empties_done: set[str] = set()          # findings whose typical run was made to return nothing where production's does
        result["scales_skipped"] = []
        result["server_version"] = sb.server_version()
        result["runtime"] = sb.runtime
        # at or under both, a baseline is already cheap: a smaller read is noise (verdict), and blockers.py says so
        result["floors"] = {"bytes": int(getattr(sb, "floor_bytes", 0) or 0), "rows": int(getattr(sb, "floor_rows", 0) or 0)}
        if before_load is not None:
            # the plan gate (plangate.py): every statement planned on the empty schema first; what does not plan is not loaded for
            t_gate = time.monotonic()
            asked = {c.get("finding") for c in rank.get("candidates") or []}
            rank, result["plan_gate"] = before_load(sb, rank)
            timer.add("plan_gate", time.monotonic() - t_gate)
            gone = asked - {c.get("finding") for c in rank.get("candidates") or []}
            if gone:
                # the rows placed for a statement the gate refused (a fixture of its parameter values) are not placed: it
                # never runs, and the next scan's baseline pass leaves it out before the bench, so its tables keep their key
                profile = {**profile, "tables": [{**t, "fixtures": [x for x in t["fixtures"] if x.get("id") not in gone]}
                                                 if t.get("fixtures") else t for t in profile.get("tables") or []]}
            if sb.unread_reader is not None:
                # the columns named by the statements that plan, not by those the gate refused (they never run): the same
                # set the next scan has, whose baseline pass leaves the refused ones out before the bench. Counted with
                # them, the load key of a table they name changed between the first scan and the next, and saved test
                # data was loaded again once
                sb.unread_reader = read_columns(rank)
        on_event("sandbox_ready", f"{engine.label} {result['server_version']}",
                 {"server_version": result["server_version"], "scales": list(scales), "candidates": len(rank["candidates"]),
                  "engine_version_requested": result["engine_version_requested"], "engine_version": version})
        stopped = False                 # the time budget ended the run (mode "stop"): the scales after it are not loaded
        for n, fraction in enumerate(scales):
            if stopped:
                result["scales"].append({"fraction": fraction, "tables": [], "findings": [benchorder.not_measured(c["finding"]) for c in rank["candidates"]],
                                         "partial": True})
                continue
            if previous_rows and growth > 1:
                most, planned = scale_growth(sb, rank, profile, max_rows, fraction, previous_rows, measured_row_bytes,
                                             settings.get("min_table_rows"))
                if most < growth:
                    # the disk (or the real row counts) bounds every table near the size it already had: the same measurement again
                    skipped = {"fraction": fraction, "most_growth": round(most, 2), "min_scale_growth": growth,
                               "reason": f"no table could grow by x{growth:g} over the previous scale (at most x{most:.2f}): the sandbox's disk "
                                         "or the real row counts bound them; loading this scale would measure the same thing again",
                               "tables": {t: {"rows_previous": previous_rows.get(t), "rows_planned": r} for t, r in planned.items()}}
                    result["scales_skipped"].append(skipped)
                    log(f"[yellow]scale {fraction:g} skipped: {skipped['reason']}[/yellow]")
                    on_event("scale_skipped", f"Scale {fraction:g} skipped", {"scale": n, "fraction": fraction, "most_growth": skipped["most_growth"]})
                    continue
            log(f"scale {fraction:g}: loading data")
            scale_began = time.monotonic()
            if hasattr(sb, "neighbours"):
                # on a shared host what other containers hold is memory this server's limit does not have (it follows the
                # host's free memory), so a run beside them is said, not left to fail with code 241
                near = {**sb.neighbours(), **({"memory_state": sb.memory_state()} if hasattr(sb, "memory_state") else {}), "fraction": fraction}
                result["memory"]["neighbours"].append(near)
                if near.get("containers"):
                    log(f"[yellow]the sandbox is not alone on its host: {near['containers']} other container(s) hold "
                        f"{near['memory_bytes'] / 1e6:,.0f} MB; the server's memory limit is {(near.get('memory_state') or {}).get('limit', 0) / 1e6:,.0f} MB "
                        + ("now, fixed by the container's memory cap (clickhouse_memory_share)" if getattr(sb, "memory_cap", 0) else
                           "now and follows the host's free memory, so memory figures and fits are measured beside them") + "[/yellow]")

            def at_scale(name: str, label: str, counts: dict, fraction=fraction, n=n) -> None:
                on_event(name, label, {"scale": n, "fraction": fraction, **counts})

            at_scale("scale_started", f"Scale {fraction:g}: loading data", {"tables": len(rank["table_definitions"])})
            # the fixtures that say how many rows a run reads (the statements production ran) get their share of this
            # scale's tables (target_shares), before anything is placed
            by_name_now = {t["name"]: t for t in profile["tables"]}
            least_now = MIN_TABLE_ROWS if settings.get("min_table_rows") is None else max(int(settings["min_table_rows"]), 1)
            if hasattr(sb, "free_bytes"):
                _, planned_rows = sizing(sb, rank, by_name_now, max_rows, fraction, least_now, measured_row_bytes, tuple(realism),
                                         sb.free_bytes() + sum(held_bytes(sb, list(by_name_now)).values()))
            else:
                planned_rows = {n: sandbox_rows(t["rows"], capped_max_rows(sb, n, max_rows), fraction, least_now) for n, t in by_name_now.items()}
            profile, span_notes = datagen.widen_times(profile, settings.get("time_span_min_days"))
            for span_note in span_notes[:20]:
                log(span_note)
            profile, share_notes = target_shares(profile, planned_rows)
            groups = plan_groups(rank, related, planned_rows, by_name_now, measured_row_bytes, tuple(realism), settings,
                                 together=getattr(after_scale, "together", None)) if len(rank["candidates"]) else \
                [{"findings": set(), "tables": {d["name"] for d in rank["table_definitions"]}, "units": []}]
            # (no candidate: a follow-up proof of a loop member made runnable by rule needs only its tables. The empty
            # list that stood here made take_group fail: "list indices must be integers or slices, not str")
            if n < len(scales) - 1 and settings.get("skip_scales_that_add_nothing") is not False and groups and groups != [[]]:
                # a load group whose every table the largest scale loads at the size it has here (it cannot grow), or at the
                # real catalog's row count, is measured there only: this scale would measure the same rows, or a cut-down copy
                # of a table whose real size is known. Its fit gets this scale's round at the largest scale instead.
                keep_g = []
                for g in groups:
                    why = settled_why(g, by_name_now, planned_rows, real_tables, max_rows, scales[-1], least_now, growth,
                                      getattr(sb, "row_caps", None))
                    if why:
                        result.setdefault("scales_skipped_groups", []).append({"fraction": fraction, "findings": sorted(g["findings"]),
                                                                               "tables": sorted(g["tables"]), "reason": why})
                        for f in g["findings"]:
                            fit_extra[f] = fit_extra.get(f, 0) + 1
                    else:
                        keep_g.append(g)
                if len(keep_g) < len(groups):
                    log(f"scale {fraction:g}: {len(groups) - len(keep_g)} of {len(groups)} load group(s) measured at the largest scale only "
                        "(their tables have the same rows there, or the real catalog's; setting skip_scales_that_add_nothing in the bench table of codecop.toml)")
                groups = keep_g
            if heat:
                groups = benchorder.order_groups(groups, heat)      # hottest first: a run reported early has measured what matters most
            if len(groups) > 1:
                log(f"scale {fraction:g}: {len(groups)} groups of tables that no candidate reads together, loaded and measured one after "
                    "another (memory; setting group_loads in the bench table of codecop.toml)")
            tables: list[dict] = []
            findings: list[dict] = []
            fit_history: list[dict] = []
            group_records: list[dict] = []
            grouped: list[dict] | None = None
            insert_measured = 0
            clock = None
            ratio_seen: float | None = None
            pending = list(groups)
            g_index = 0
            kept: dict[str, dict] = {}          # tables of the previous group the next one reads too: left loaded
            fresh = int(getattr(sb, "fresh_resident", 0) or 0)

            def so_far(current: list[dict], current_tables: list[dict]) -> dict:
                """The result as it stands, the candidates not measured yet recorded as such (the time budget's report)."""
                done = {f["finding"] for f in findings} | {f["finding"] for f in current}
                left = [benchorder.not_measured(c["finding"]) for c in rank["candidates"] if c["finding"] not in done]
                seen_t = {t["name"] for t in current_tables}
                sc = {"fraction": fraction, "tables": [t for t in tables if t["name"] not in seen_t] + list(current_tables),
                      "findings": list(findings) + list(current) + left, "partial": True}
                later = [{"fraction": f2, "tables": [], "findings": [benchorder.not_measured(c["finding"]) for c in rank["candidates"]],
                          "partial": True} for f2 in scales[n + 1:]]
                part = {**result, "partial": True, "scales": result["scales"] + [sc] + later,
                        "time_budget": {"reached": True, "mode": deadline.mode, "not_measured_yet": len(left),
                                        "elapsed_s": round(time.monotonic() - started, 1)}}
                part["summary"] = summary(part)
                part["outcomes"] = blockers_mod.for_bench(rank, part, blocker_settings)
                return part

            def budget_check(current: list[dict], current_tables: list[dict]) -> bool:
                """True when the run stops here (the time budget is reached and its mode is "stop")."""
                if deadline is None or not deadline.due():
                    return False
                if not deadline.fired:
                    deadline.fired = True
                    part = so_far(current, current_tables)
                    log(f"[yellow]{deadline.said(started)}: the report so far is written; "
                        f"{part['time_budget']['not_measured_yet']} statement(s) not measured yet"
                        + (" are measured now, hottest first" if deadline.mode == "continue" else "; `codecop scan --continue` measures them")
                        + " (settings time_budget_min, after_time_budget in the scan table of codecop.toml)[/yellow]")
                    if on_budget is not None:
                        try:
                            on_budget(part)
                        except Exception as e:      # noqa: BLE001 -- the report so far is a convenience: the run goes on
                            log(f"[yellow]the report so far could not be written: {type(e).__name__}: {e}[/yellow]")
                return deadline.mode == "stop"
            while pending:
                if budget_check([], []):
                    findings += [benchorder.not_measured(f) for g in pending for f in sorted(g["findings"])]
                    pending, stopped = [], True
                    result["partial"] = True
                    result["time_budget"] = {"reached": True, "mode": "stop", "elapsed_s": round(time.monotonic() - started, 1)}
                    break
                group, pending, budget = take_group(pending, ratio_seen, sb, planned_rows, by_name_now, measured_row_bytes, tuple(realism), settings)
                g_index += 1
                for g_attempt in (1, 2):
                    try:
                        g_rank = {**rank, "candidates": [c for c in (benchorder.order_candidates(rank["candidates"], heat) if heat else rank["candidates"])
                                                         if c["finding"] in group["findings"]],
                                  "table_definitions": [d for d in rank["table_definitions"] if d["name"] in group["tables"]]}
                        restarts_before = len(getattr(sb, "restarts", []) or [])
                        if group.get("split") and len(groups) >= 1:
                            log(f"group {g_index}: split to fit the memory budget: {len(group['findings'])} candidate(s) of a group of tables that "
                                "do not fit together; the rest follow, reusing the tables they share")
                        g_heavy = None if heavy is None else {**heavy, "candidates": [h for h in heavy["candidates"] if h.get("heavy_of") in group["findings"]]}
                        if len(groups) > 1:
                            log(f"group {g_index}: {len(g_rank['candidates'])} candidate(s) on {', '.join(sorted(group['tables']))}")
                        started_at = sb.server_now() if hasattr(sb, "server_now") else None
                        if hasattr(sb, "clock"):
                            sb.clock = None
                        reuse = [kept[d["name"]] for d in g_rank["table_definitions"] if d["name"] in kept]
                        to_load = {**g_rank, "table_definitions": [d for d in g_rank["table_definitions"] if d["name"] not in kept]}
                        if reuse:
                            log(f"group {g_index}: {len(reuse)} table(s) still loaded from the group before: {', '.join(t['name'] for t in reuse)}")
                        with timer.time("load", len(to_load["table_definitions"])):
                            g_tables = reuse + load_tables(sb, to_load, profile, max_rows, fraction, log, at_scale, real_tables=real_tables, relations=related,
                                                           row_bytes=measured_row_bytes, min_kept_share=settings.get("min_kept_share"),
                                                           min_table_rows=settings.get("min_table_rows"), part_size_ratio=ratio_setting,
                                                           row_factor=group.get("row_factor"), memory_retries=settings.get("memory_retries"))
                        # a table whose parts were cut by time carries the shape it was cut to, so the fit can change it (parts.py)
                        shapes = {t["name"]: t["part_layout"] for t in g_tables if (t.get("part_layout") or {}).get("parts_hold") == "time ranges"}
                        if shapes:
                            profile = {**profile, "tables": [{**pt, "part_shape": {**(pt.get("part_shape") or {}), "ratio": shapes[pt["name"]]["part_size_ratio"],
                                                                                  "basis": shapes[pt["name"]]["part_size_basis"]}}
                                                             if pt["name"] in shapes else pt for pt in profile["tables"]]}
                        first_seen = [c for c in g_rank["candidates"] if c["finding"] not in empties_done]
                        empties_done.update(c["finding"] for c in g_rank["candidates"])
                        if first_seen and "fit" in realism and production and fit_rounds > 0:
                            # a query whose typical production run returns nothing gets a typical run that returns nothing (fidelity.py);
                            # at the first scale its load group is measured at
                            strings = {t["name"]: {c for c, ty in sb.column_types(t["name"]).items() if base_type(ty) == "String"}
                                       for t in g_tables if t.get("ok")} if hasattr(sb, "column_types") else None
                            keys = {d["name"]: sorting_key(d.get("create_sql") or "") for d in g_rank["table_definitions"]}
                            profile, empties = fidelity.empty_runs(first_seen, production, profile, strings, keys)
                            result.setdefault("empty_runs", []).extend(empties)
                            made = [e["finding"] for e in empties if e["empty"]]
                            if made:
                                log(f"{len(made)} typical run(s) return nothing, as production's median run does: {', '.join(made)} "
                                    "(parameter values no row holds; the variants are also measured on the heavy run)")
                        # what a row really took, indexes included: the next, larger scale is sized by it
                        measured_row_bytes.update({t["name"]: t["bytes_on_disk"] / t["rows"] for t in g_tables
                                                   if t.get("ok") and t.get("rows") and t.get("bytes_on_disk")})
                        # one instant for every measured query of this group, taken after the data (generated up to "now") is in
                        g_clock = sb.freeze_clock() if hasattr(sb, "freeze_clock") else None
                        clock = clock or g_clock
                        sizes_loaded = {t["name"]: t["target_rows"] for t in g_tables if t.get("ok") and t.get("target_rows")}

                        def reload(changed_profile: dict, names: set[str], g_rank=g_rank, g_tables=g_tables, sizes_loaded=sizes_loaded) -> set[str]:
                            """Rebuild these tables (a fit round): the names that were built before and could not be rebuilt."""
                            was_ok = {t["name"] for t in g_tables if t.get("ok")}
                            again = load_tables(sb, g_rank, changed_profile, max_rows, fraction, log, only=names,
                                                keep_rows=sizes_loaded, real_tables=real_tables, min_kept_share=settings.get("min_kept_share"),
                                                min_table_rows=settings.get("min_table_rows"), part_size_ratio=ratio_setting,
                                                memory_retries=settings.get("memory_retries"))
                            for entry in again:
                                at = next((i for i, t in enumerate(g_tables) if t["name"] == entry["name"]), None)
                                if at is None:
                                    g_tables.append(entry)
                                else:
                                    g_tables[at] = entry
                            return {e["name"] for e in again if not e.get("ok") and e["name"] in was_ok}

                        # the statements production ran: their time window ends where the sandbox's data ends (anchor_times)
                        anchored = anchor_times(sb, g_rank["candidates"], g_clock)
                        if anchored:
                            result.setdefault("time_windows", []).extend({**a, "fraction": fraction} for a in anchored)
                        reach = measured_reach(sb, g_rank, profile)
                        if reach:
                            # a window on a time the profile writes as an expression: the share inside it is read on the loaded table,
                            # and the fixtures are given the share that holds the rows a run reads there
                            profile, again_notes = target_shares(profile, {t["name"]: t.get("target_rows") or planned_rows.get(t["name"]) for t in g_tables}, reach)
                            share_notes = [s for s in share_notes if (s["table"], str(s["fixture"])) not in reach] + [s for s in again_notes if (s["table"], str(s["fixture"])) in reach]
                            changed = {t for t, _ in reach}
                            with timer.time("reload_time_window", len(changed)):
                                reload(profile, changed)
                            log(f"rows inside the time window measured on {', '.join(sorted(changed))}: shares set from them and reloaded")
                        if "fit" in realism and production and fit_rounds > 0:
                            try:
                                with timer.time("fit"):
                                    extra = max((fit_extra.get(c["finding"], 0) for c in g_rank["candidates"]), default=0)
                                    profile, g_fit = fit_to_production(sb, g_rank, profile, production, reload, log, fit_rounds + extra, g_heavy)
                            except SandboxError as e:
                                # the server stopped in the fit (memory): the group is measured on what it has, unfitted, and said
                                why = sb.revive() if hasattr(sb, "revive") else ""
                                log(f"[yellow]group {g_index}: the sandbox stopped during the fit ({why or e}); measured without the fit[/yellow]")
                                result.setdefault("fit_stopped", []).append({"group": g_index, "fraction": fraction, "why": why or str(e)[:200]})
                                g_fit = []
                            fit_history += [{**h, "group": g_index} for h in g_fit] if len(groups) > 1 else g_fit
                        with timer.time("measure", len(g_rank["candidates"])):
                            g_findings = measure_group(sb, g_rank, g_tables, profile, production, heavy, runs, log, at_scale, result,
                                                       [c["finding"] for c in rank["candidates"]],
                                                       stop=None if deadline is None else (lambda done, gt=g_tables: budget_check(done, gt)))
                        if any((f.get("not_benchmarked") or {}).get("reason") == benchorder.TIME_BUDGET for f in g_findings):
                            stopped = True          # the time budget ended the run inside this group (mode "stop")
                            result["partial"] = True
                            result["time_budget"] = {"reached": True, "mode": "stop", "elapsed_s": round(time.monotonic() - started, 1)}
                        if n == len(scales) - 1:
                            # the write side of every table-level variant that read less, beside its read verdict (writecost.py);
                            # measured per group, while the group's tables are still loaded
                            from . import writecost
                            t_ic = time.monotonic()
                            got_ic = writecost.measure_findings(sb, g_rank, g_findings, settings, log)
                            insert_measured += got_ic
                            timer.add("insert_cost", time.monotonic() - t_ic, got_ic)
                        peak = sb.memory_peak_since(started_at) if started_at and hasattr(sb, "memory_peak_since") else None
                        planned_bytes = group_bytes(group["tables"], planned_rows, by_name_now, measured_row_bytes, tuple(realism))
                        if peak and planned_bytes:
                            # what the group needed above a fresh server, per planned byte: the next groups are planned by it
                            ratio_seen = max(ratio_seen or 0.0, max(peak - fresh, 0) / planned_bytes)
                        g_restarts = (getattr(sb, "restarts", []) or [])[restarts_before:]
                        group_records.append({"group": g_index, "tables": sorted(group["tables"]), "findings": sorted(group["findings"]),
                                              "planned_bytes": planned_bytes, "peak_memory_bytes": peak, "memory_budget_bytes": budget,
                                              **({"split": True} if group.get("split") else {}),
                                              **({"row_factor": round(group["row_factor"], 4)} if group.get("row_factor") else {}),
                                              **({"reused_tables": [t["name"] for t in reuse]} if reuse else {}),
                                              **({"server_restarts": g_restarts} if g_restarts else {}),
                                              **({"clock": g_clock} if g_clock else {})})
                        if len(groups) > 1:
                            log(f"group {g_index}: peak memory {(peak or 0) / 1e6:,.0f} MB for {planned_bytes / 1e6:,.0f} MB of tables planned"
                                + (f" (budget {budget / 1e6:,.0f} MB)" if budget else "")
                                + (f"; the server was restarted {len(g_restarts)} time(s) to give back memory it held" if g_restarts else ""))
                        if after_scale is not None:
                            # the group benchmark, on this load group's tables while they are loaded: a scan group's members
                            # share its table, so they are in one load group (plan_groups); the hook runs the groups whose
                            # members are all among this group's findings
                            if deadline is not None:
                                # the hooks check the time budget between their items (benchorder.checkpoint)
                                benchorder.CHECK = lambda gf=g_findings, gt=g_tables: budget_check(gf, gt)
                            try:
                                with timer.time("groups_loops_advisor"):
                                    part = after_scale(sb, g_tables, profile, fraction, findings=set(group["findings"]))
                            except SandboxError as e:
                                sb.revive()
                                part = [{"skip": "sandbox_could_not_run", "error": str(e)[:300]}]
                            except Exception as e:      # noqa: BLE001 -- the groups, loops and advisor of this load group: said, the run goes on
                                log(f"[red]group {g_index}: the groups, loops and advisor could not finish: {type(e).__name__}: {e}[/red]")
                                result.setdefault("could_not_finish", []).append(
                                    {"step": "groups, loops and advisor", "group": g_index, "fraction": fraction,
                                     "reason": f"{type(e).__name__}: {e}"[:300]})
                                part = None
                            finally:
                                benchorder.CHECK = None
                            if part is not None:
                                grouped = (grouped or []) + list(part)
                        if n == len(scales) - 1 and tenant_choice.get("column"):
                            # after the advisor's indexes were measured on this group (their large-tenant verdicts, tenantcurve.py)
                            with timer.time("large_tenant"):
                                try:
                                    tenantcurve.measure_findings(sb, g_rank, g_findings, g_tables, profile, tenant_choice, settings, log, tenant_state,
                                                                 on_event=on_event)
                                except Exception as e:      # noqa: BLE001 -- the stage never fails the scan; said in its counts
                                    log(f"large tenant: this group not measured ({str(e).splitlines()[0][:160] if str(e) else type(e).__name__})")
                                    tenant_state["groups_failed"] = tenant_state.get("groups_failed", 0) + 1
                        if getattr(sb, "engine", "") == "postgres":
                            from . import writecost
                            writecost.release_sources(sb)       # the rows the insert-side measurements of this group shared
                        # live progress: the sandbox time so far and what is left, projected from the candidates done
                        units_total = max(len(rank["candidates"]) * len(scales), 1)
                        units_done = n * len(rank["candidates"]) + len({f["finding"] for f in findings} | set(group["findings"]))
                        spent_s = time.monotonic() - started
                        left_s = spent_s * max(units_total - units_done, 0) / max(units_done, 1)
                        log(f"progress: scale {fraction:g}, load group {g_index}: {spent_s / 60:.0f} min of sandbox time so far, "
                            f"about {left_s / 60:.0f} min left ({units_done} of {units_total} candidate-scales)")
                        # under a minute reads "under 1 min", not "0 min"; nothing done yet: no time left is projected
                        mins = lambda s: "under 1 min" if s < 60 else f"{s / 60:.0f} min"     # noqa: E731
                        on_event("progress", f"{mins(spent_s)} so far" + (f", about {mins(left_s)} left" if units_done else ""),
                                 {"elapsed_s": round(spent_s), "left_s": round(left_s) if units_done else None, "done": units_done,
                                  "total": units_total})
                        seen = {t["name"] for t in g_tables}
                        tables = [t for t in tables if t["name"] not in seen] + g_tables
                        findings += g_findings
                        kept = {}
                        if pending and hasattr(sb, "release"):
                            # the tables the next group reads too stay loaded (built once); the others' disk and memory go to it
                            following = set(pending[0]["tables"]) if pending else set()
                            kept = {t["name"]: t for t in g_tables if t["name"] in following and t.get("ok") and not t.get("changed_in_place")}
                            gone = [t["name"] for t in g_tables if t["name"] not in kept]
                            if settings.get("keep_released_tables") is not False and isinstance(getattr(sb, "loaded", None), dict):
                                # a sandbox kept for the run's later benches: the tables stay on disk for them (a follow-up
                                # proof reads them as loaded) until a load needs their disk (load_tables); their caches go now
                                sb.releasable = set(getattr(sb, "releasable", None) or ()) | set(gone)
                                if hasattr(sb, "drop_caches"):
                                    sb.drop_caches()
                            else:
                                sb.release(gone)
                                for name_gone in gone:
                                    if isinstance(getattr(sb, "loaded", None), dict):
                                        sb.loaded.pop(name_gone, None)      # dropped: a later run loads it again
                            if hasattr(sb, "bound_memory"):
                                event = sb.bound_memory(f"after group {g_index}")
                                if event:
                                    log(f"[yellow]server restarted after group {g_index}: {event['why']}; RSS "
                                        f"{event['resident_before'] / 1e6:,.0f} -> {event['resident_after'] / 1e6:,.0f} MB[/yellow]")
                        break
                    except SandboxError as e:
                        # the sandbox was lost (the host killed it, it did not come back): the group runs once more on a fresh
                        # sandbox; when that is lost too, its candidates are recorded as not judged and the run goes on
                        why = str(e)[:300]
                        kept = {}
                        try:
                            sb.stop()
                            sb.start()
                            if isinstance(getattr(sb, "loaded", None), dict):
                                sb.loaded.clear()               # a fresh sandbox holds no table
                            fresh_ok = True
                        except SandboxError as again:
                            fresh_ok, why = False, f"{why}; a fresh sandbox did not start: {str(again)[:200]}"
                        result.setdefault("sandbox_lost", []).append({"fraction": fraction, "group": g_index, "attempt": g_attempt,
                                                                     "why": why, "fresh_sandbox": fresh_ok})
                        log(f"[red]group {g_index}: the sandbox was lost ({why})[/red]" + ("; the group runs again on a fresh sandbox"
                            if g_attempt == 1 and fresh_ok else "; its candidates are not judged"))
                        if g_attempt == 1 and fresh_ok:
                            continue
                        lost_groups = [group] + (pending if not fresh_ok else [])
                        done = {f["finding"] for f in findings}
                        findings += [lost_record(f, why) for g in lost_groups for f in sorted(g["findings"]) if f not in done]
                        if not fresh_ok:
                            pending = []
                        break
                if on_checkpoint is not None:
                    # what is measured so far, written as it lands: a run that is lost later keeps it
                    on_checkpoint({**result, "partial": True, "scales": result["scales"] + [{"fraction": fraction, "tables": list(tables),
                                                                                           "findings": list(findings), "partial": True}]})
            timer.scales.append({"fraction": fraction, "s": round(time.monotonic() - scale_began, 1), "load_groups": g_index,
                                 "tables": len(tables), "candidates": len(findings)})
            previous_rows = {t["name"]: int(t["target_rows"]) for t in tables if t.get("ok") and t.get("target_rows")}
            order = {c["finding"]: i for i, c in enumerate(rank["candidates"])}
            findings.sort(key=lambda f: order.get(f["finding"], len(order)))
            # which statement a record measured: a later pass may give its finding id to another one (write ids are
            # numbered per pass), and merges keep records by id (report.build_findings takes a record only for its own)
            ids = {c["finding"]: c.get("id") for c in rank["candidates"]}
            for f in findings:
                if ids.get(f.get("finding")):
                    f.setdefault("candidate_id", ids[f["finding"]])
            position = {d["name"]: i for i, d in enumerate(rank["table_definitions"])}
            tables.sort(key=lambda t: position.get(t["name"], len(position)))
            if n == len(scales) - 1:
                from . import writecost
                result["insert_cost"] = {**writecost.settings_of(settings), "measured": insert_measured}
            result["scales"].append({"fraction": fraction, "tables": tables, "findings": findings,
                                     **({"groups": grouped} if grouped is not None else {}),
                                     **({"clock": clock} if clock else {}),
                                     **({"load_groups": group_records} if len(group_records) > 1 else {}),
                                     **({"fixture_shares": share_notes} if share_notes else {}),
                                     **({"part_shapes": {t["name"]: t["part_shape"] for t in profile["tables"] if t.get("part_shape")}}
                                        if any(t.get("part_shape") for t in profile["tables"]) else {}),
                                     **({"fit": fit_history, "fitted_fixtures": {t["name"]: t.get("fixtures") or [] for t in profile["tables"]},
                                         "param_overrides": profile.get("param_overrides") or {}} if fit_history else {})})
        statements_timing = sb.activity.record() if hasattr(sb, "activity") else None
        if getattr(sb, "filled_reads", None):
            # statements that named a column holding filler: their rows and bytes read stand, the values they compared do not
            result["filled_reads"] = list(sb.filled_reads)
            result["limits"].append(f"{len(sb.filled_reads)} measured statement(s) named a column that held filler (filled_reads): "
                                    "their rows and bytes read are the full table's, the values they filtered or returned are not.")
            log(f"[yellow]{len(sb.filled_reads)} measured statement(s) named a column that held filler: see filled_reads in bench.json[/yellow]")
        if getattr(sb, "stripped", None):
            result["stripped"] = sorted(set(sb.stripped))
        testdata.note_bench(sb, rank, result)      # what each table was filled to, for the saved record
        td = testdata.summary(sb)
        if td:
            # the data this run was measured on: a copy of the saved test data, or loaded from empty (testdata.py)
            result["test_data"] = td
        if getattr(sb, "restarts", None):
            # restarts that gave back memory the server held (engines/clickhouse.bound_memory): events, not failures
            result["memory"]["server_restarts"] = list(sb.restarts)
        if getattr(sb, "revivals", None):
            # the server stopped (or a connection dropped) between statements and was started again (engines/clickhouse._http)
            result.setdefault("memory", {})["server_revivals"] = list(sb.revivals)
        if getattr(sb, "memory_cap", None):
            result.setdefault("memory", {})["container_cap_bytes"] = int(sb.memory_cap)     # engines/clickhouse_server.py
    if any(s.get("clock") for s in result["scales"]):
        result["limits"].append("Every reading of the clock in a measured query (now(), CURRENT_DATE, today()) is one fixed instant, taken "
                                "after the data was loaded, so a baseline and its variants see the same time window.")
    result["relations_skipped"] = [{**_public(r), "table": r["table"], "reason": r["reason"]} for r in related["skipped"]]
    judge_timeouts(result)
    result["summary"] = summary(result)
    # why each candidate did or did not end with a verified win: state, reason code, evidence (blockers.py)
    result["outcomes"] = blockers_mod.for_bench(rank, result, blocker_settings)
    result["duration_s"] = round(time.monotonic() - started, 1)
    cuts = [{"finding": f["finding"], **f["cut"]} for sc in result["scales"] for f in sc.get("findings") or [] if f.get("cut")]
    result["timing"] = {**timer.record(result["duration_s"]), **({"cut": cuts} if cuts else {}),
                        **({"statements": statements_timing} if statements_timing else {}),
                        # each table load: seconds, rows, bytes (a table reused from an earlier bench of the run: reused)
                        "tables": [{"name": t["name"], "fraction": sc.get("fraction"), "load_s": t.get("load_s"), "rows": t.get("rows"),
                                    "bytes_on_disk": t.get("bytes_on_disk"), **({"reused": True} if t.get("reused_from_earlier_run") else {})}
                                   for sc in result["scales"] for t in sc.get("tables") or []
                                   if t.get("load_s") is not None or t.get("reused_from_earlier_run")]}
    return result


# What one unit of sandbox work takes before this repository has a bench of its own (`timing` in bench.json): a table
# load, a candidate measured at one scale (its baseline, its variants, their sameness and CPU runs), an insert-side
# measurement (an index on the largest table copy), an advisor suggestion (built, every statement it serves measured).
# Rough priors (PostgreSQL 17, podman on a laptop).
SECONDS_PRIOR = {"load": 6.0, "measure": 8.0, "insert_cost": 20.0, "advisor": 25.0}


def estimate_seconds(candidates: int, tables: int, scales: int, index_variants: int, advisor: int,
                     history: dict | None = None) -> dict:
    """The sandbox time a bench is planned to take: (low, high) seconds and the basis, from the last bench's `timing` of
    this out dir (per unit of work) when there is one, else SECONDS_PRIOR. Low is 0.6x and high 1.6x the middle."""
    rates, basis = dict(SECONDS_PRIOR), "prior"
    phases = ((history or {}).get("timing") or {}).get("by_phase") or {}
    for k in ("load", "measure", "insert_cost"):
        p = phases.get(k) or {}
        if p.get("n") and p.get("s") is not None:
            rates[k], basis = float(p["s"]) / max(int(p["n"]), 1), "learned"
    hooks = phases.get("groups_loops_advisor") or {}
    n_adv = int(((history or {}).get("timing") or {}).get("advisor_suggestions") or 0)
    if hooks.get("s") and n_adv:
        rates["advisor"], basis = float(hooks["s"]) / n_adv, "learned"
    mid = (rates["load"] * tables * scales + rates["measure"] * candidates * scales + rates["insert_cost"] * index_variants
           + rates["advisor"] * advisor)
    return {"low_s": int(mid * 0.6), "high_s": int(mid * 1.6), "basis": basis, "rates": {k: round(v, 2) for k, v in rates.items()}}


class PhaseTimer:
    """Wall-clock seconds by phase of one bench run (bench.json `timing`): what the next run's estimate learns from."""

    def __init__(self):
        self.s: dict[str, float] = {}
        self.n: dict[str, int] = {}
        self.scales: list[dict] = []

    def add(self, phase: str, seconds: float, n: int = 1) -> None:
        self.s[phase] = self.s.get(phase, 0.0) + max(float(seconds), 0.0)
        self.n[phase] = self.n.get(phase, 0) + int(n)

    def time(self, phase: str, n: int = 1):
        timer = self

        class _T:
            def __enter__(self):
                self.t = time.monotonic()
                return self

            def __exit__(self, *exc):
                timer.add(phase, time.monotonic() - self.t, n)
                return False
        return _T()

    def record(self, total: float) -> dict:
        known = sum(self.s.values())
        return {"total_s": round(total, 1), "by_phase": {k: {"s": round(v, 1), "n": self.n.get(k, 0)} for k, v in sorted(self.s.items(), key=lambda kv: -kv[1])},
                "other_s": round(max(total - known, 0.0), 1), "by_scale": self.scales}


def settled_why(group: dict, by_name: dict, planned_rows: dict[str, int], real_tables: dict | None, max_rows: int, largest: float,
                least: int, growth: float, caps: dict | None = None) -> str:
    """Why a load group adds nothing at this (smaller) scale, or "": every table it loads either has here the rows the
    largest scale gives it (it cannot grow by `growth`: the same measurement twice), or is loaded at the largest scale at
    its real row count from the pulled catalog (this scale would measure a cut-down copy of a table whose size is known)."""
    if not group or not group.get("findings") or not group.get("tables"):
        return ""
    reasons = set()
    for name in group["tables"]:
        t = by_name.get(name)
        if t is None:
            return ""
        mr = min(int(max_rows), int(((caps or {}).get(name) or {}).get("max_rows") or max_rows))     # a byte cap (sizecap.py)
        last = sandbox_rows(int(t.get("rows") or 0), mr, largest, least)
        now = int(planned_rows.get(name) or sandbox_rows(int(t.get("rows") or 0), mr, largest, least))
        real = int(((real_tables or {}).get(name) or {}).get("rows") or 0)
        if now and last < now * growth:
            reasons.add("same_rows")
        elif real and last == real:
            reasons.add("real_row_count")
        else:
            return ""
    return "real_row_count" if reasons == {"real_row_count"} else "same_rows" if reasons == {"same_rows"} else "same_rows_or_real_row_count"


# One sandbox for every bench of a run (`codecop scan`: the free measurements, the proof of the agent's answers, the follow-up):
# kept running between them, so a table loaded with the same definition, profile and rows is not loaded again
# (load_tables, `sb.loaded`). Off unless a caller turns it on (keep_sandbox); close_kept() stops it.
KEPT: dict = {"on": False, "sb": None, "key": None}
# The scan's time budget (benchorder.Deadline), set by `codecop scan` for every bench of the scan; None: no budget.
DEADLINE = None


def keep_sandbox(on: bool = True) -> None:
    KEPT["on"] = bool(on)
    if not on:
        close_kept()


def close_kept(seal: bool = True, switching: bool = False) -> None:
    """`switching`: another sandbox replaces this one in the middle of the scan: its copy of the saved test data is let go
    unsealed, and the next sandbox of the engine starts on its own copy (testdata.detach)."""
    sb, KEPT["sb"], KEPT["key"] = KEPT.get("sb"), None, None
    if sb is not None:
        try:
            # saved test data: sealed and the record written; a sandbox let go unsealed still writes what it filled
            testdata.finish(sb, log=KEPT.get("log") or (lambda msg: None), unsealed="" if seal and not switching else
                            "replaced by another sandbox before the scan ended" if switching else "the sandbox was lost")
        except Exception as e:      # noqa: BLE001 -- the scan's results stand without it
            (KEPT.get("log") or (lambda msg: None))(f"[yellow]saved test data not kept: {type(e).__name__}: {str(e)[:200]}[/yellow]")
        try:
            sb.__exit__(None, None, None)
        except Exception:       # noqa: BLE001 -- stopping a sandbox that is already gone
            pass
        testdata.discard(sb)
        if switching:
            testdata.detach(sb)


class _Kept:
    def __init__(self, engine, version: str, runtime: str | None):
        self.engine, self.version, self.runtime = engine, version, runtime

    def __enter__(self):
        key = (self.engine.name, self.version, self.runtime)
        sb = KEPT.get("sb")
        if sb is not None and KEPT.get("key") == key:
            try:
                if not hasattr(sb, "_answers") or sb._answers():
                    sb.reused_from_earlier_run = True
                    return sb
            except Exception:       # noqa: BLE001
                pass
            close_kept(seal=False, switching=True)
        elif sb is not None:
            (KEPT.get("log") or (lambda msg: None))(f"[dim]another sandbox for this bench ({KEPT.get('key')} -> {key})[/dim]")
            close_kept(seal=False, switching=True)
        made = self.engine.sandbox(self.version, runtime=self.runtime)
        # saved test data (testdata.py): the sandbox starts on a copy of the saved database, or on an empty volume
        att = testdata.attach(self.engine.name, self.version, getattr(made, "runtime", None) or self.runtime or "",
                              log=KEPT.get("log") or (lambda msg: None))
        try:
            sb = made.__enter__()
        except BaseException:
            from .engines import base as _base
            _base.GIVEN_VOLUME.clear()
            if att is not None:
                testdata.ATTACHED.pop(self.engine.name, None)
                testdata.discard(type("_Gone", (), {"testdata": att})())
            raise
        sb.loaded = {}              # table -> (load key, entry): what is loaded now, for the next run of this process
        if att is not None:
            testdata.started(sb, att)
        KEPT["sb"], KEPT["key"] = sb, key
        return sb

    def __exit__(self, *exc):
        if exc and exc[0] is not None and issubclass(exc[0], (SandboxError, KeyboardInterrupt)):
            close_kept(seal=False)  # a lost or interrupted sandbox is not kept, nor saved
        return False


def sandbox_of(engine, version: str, runtime: str | None):
    """The sandbox of a bench run: a fresh one (stopped at the end), or the run's kept one (keep_sandbox)."""
    if KEPT.get("on"):
        return _Kept(engine, version, runtime)
    return engine.sandbox(version, runtime=runtime)


def load_key(definition: dict, prof: dict | None, wanted: int, factor: float, row_factor, part_size_ratio, realism: tuple,
             keep: int | None, real: dict | None, parents: list, named: list | None = None, extra: list | None = None) -> str:
    """What a loaded table depends on: its definition, its profile (columns, fixtures), the rows planned, the realism,
    the tables it follows and, when unread columns are filled, which columns the run's statements name; with saved test
    data (`extra`, testdata.key_extra) also the generator version, the server image and the data clock. The same key
    twice in one kept sandbox, or in the saved copy it started from: the table is not loaded again. A digest (sha256)."""
    text = json.dumps([definition.get("create_sql"), definition.get("name"), prof, wanted, round(float(factor or 1.0), 6),
                       row_factor, part_size_ratio, list(realism), keep, real, parents] + ([named] if named is not None else [])
                      + ([extra] if extra else []), sort_keys=True, default=str)
    digest = hashlib.sha256(text.encode()).hexdigest()
    log_to = os.environ.get("CODECOP_TESTDATA_KEYLOG")
    if log_to:      # what each key was made of, to see why two runs' keys differ
        with open(log_to, "a") as fh:
            fh.write(json.dumps({"name": definition.get("name"), "key": digest, "parts": json.loads(text)}, default=str) + "\n")
    return digest


def lost_record(finding: str, why: str) -> dict:
    """The record of a candidate whose load group was lost with the sandbox: not judged, with the reason."""
    detail = f"Not benchmarked: the sandbox was lost before this candidate was measured ({why[:200]})"
    return {"finding": finding, "not_benchmarked": {"reason": "sandbox_lost", "tables": [], "detail": detail},
            "baseline": Measurement(ok=False, error=detail).to_dict(), "variants": []}


TIMED_OUT = re.compile(r"canceling statement due to statement timeout|TIMEOUT_EXCEEDED|Timeout exceeded: elapsed|"
                       r"statement did not finish within", re.I)


def timed_out(record: dict) -> bool:
    base = record.get("baseline") or {}
    return not base.get("ok") and bool(TIMED_OUT.search(base.get("error") or ""))


def judge_timeouts(result: dict) -> None:
    """A baseline that hit the statement time limit at the largest scale is judged at the largest scale where it finished.

    The largest scale's record is replaced by that scale's (`judged_at`: its fraction and largest table rows), and keeps
    the timeout as a fact (`timed_out`: the scale, the rows of its largest table, the limit and the server's message), so
    the report says both. With no scale where it finished, the record stays failed and says it timed out."""
    scales = result.get("scales") or []
    if not scales:
        return
    last = scales[-1]
    rows_at = lambda sc, f: max((t.get("rows", 0) for t in sc.get("tables") or [] if t.get("ok")), default=0)  # noqa: E731
    for i, rec in enumerate(last.get("findings") or []):
        if not timed_out(rec):
            continue
        fact = {"fraction": last["fraction"], "largest_table_rows": rows_at(last, rec["finding"]),
                "statement_timeout_s": result.get("statement_timeout_s"), "error": (rec.get("baseline") or {}).get("error", "")[:200]}
        earlier = next((sc for sc in reversed(scales[:-1])
                        for f in sc.get("findings") or [] if f["finding"] == rec["finding"] and (f.get("baseline") or {}).get("ok")), None)
        if earlier is None:
            last["findings"][i] = {**rec, "timed_out": fact}
            continue
        smaller = next(f for f in earlier["findings"] if f["finding"] == rec["finding"])
        last["findings"][i] = {**smaller, "timed_out": fact,
                               "judged_at": {"fraction": earlier["fraction"], "largest_table_rows": rows_at(earlier, rec["finding"])}}


def runtime_parts(c: dict, profile: dict | None) -> list[str]:
    """What of the candidate's baseline is only known at run time once its parameters are bound (blockers.unbound_parts)."""
    try:
        bound = set(fidelity.params_of(c, profile or {}) or {})
    except Exception:       # noqa: BLE001 -- the parameters as the candidate carries them
        bound = set()
    bound |= set(c.get("params") or {})
    return blockers_mod.unbound_parts(c.get("baseline_sql") or "", bound)


def measure_group(sb, rank: dict, tables: list[dict], profile: dict, production: dict, heavy: dict | None, runs: int, log, at_scale,
                  result: dict, everyone: list[str] | None = None, stop=None) -> list[dict]:
    """Every candidate of `rank` measured on the loaded `tables`: its baseline, heavy run and variants (bench_candidate).
    `everyone`: the findings of the whole run, in order, so the progress counts are the run's and not the group's.
    `stop(findings so far) -> bool`: asked before each candidate (the time budget); True records the rest as not measured yet."""
    findings = []
    everyone = everyone or [c["finding"] for c in rank["candidates"]]
    for at_c, c in enumerate(rank["candidates"]):
        if stop is not None and stop(findings):
            findings += [benchorder.not_measured(r["finding"]) for r in rank["candidates"][at_c:]]
            break
        i = everyone.index(c["finding"]) if c["finding"] in everyone else 0

        def tell(name: str, label: str, counts: dict, i=i) -> None:
            at_scale(name, label, {**counts, "candidate": i + 1, "candidates": len(everyone)})
        blocked = blocked_by(c, tables)
        if blocked:
            findings.append({"finding": c["finding"], "not_benchmarked": blocked,
                             "baseline": Measurement(ok=False, error=blocked["detail"]).to_dict(), "variants": []})
            log(f"{c['finding']}: [yellow]not benchmarked[/yellow]: {blocked['detail'][:200]}")
            tell("baseline", f"{c['finding']} not benchmarked", {"finding": c["finding"], "ok": False, "not_benchmarked": True,
                                                              "variants": len(c["variants"])})
            continue
        left = runtime_parts(c, profile)
        if left:
            # a placeholder no value is known for, or a part discover could not read: sent as it is it fails as a syntax
            # error; it is classed here, before anything runs, and is not counted as a failure of the sandbox
            detail = blockers_mod.runtime_detail(left)
            findings.append({"finding": c["finding"], "not_benchmarked": {"reason": blockers_mod.RUNTIME_TEXT, "detail": detail, "parts": left[:8]},
                             "baseline": Measurement(ok=False, error=detail).to_dict(), "variants": []})
            log(f"{c['finding']}: [yellow]{detail}[/yellow]")
            tell("baseline", f"{c['finding']} not benchmarked", {"finding": c["finding"], "ok": False, "not_benchmarked": True,
                                                              "variants": len(c["variants"])})
            continue
        try:
            largest = max((t.get("rows", 0) for t in tables if t["name"] in c.get("tables", [])), default=0)
            known = {"production": production[c["finding"]], "table_rows": largest} if c["finding"] in production else {}
            heavy_id = c["finding"] + fidelity.HEAVY
            if known and heavy and heavy_id in heavy["production"]:
                known["heavy"] = {"params": fidelity.params_of({**c, "finding": heavy_id}, profile), "production": heavy["production"][heavy_id]}
            elif known and heavy:
                known["heavy"] = next(({"built": False, "reason": n.get("reason", "")} for n in heavy["notes"]
                                       if n["finding"] == c["finding"] and not n["built"]), None)
            if known and not (known.get("heavy") or {}).get("params") and any(v.get("rule") == "empty_runs" for v in c.get("variants") or []):
                # an empty-runs scenario with no heavy run built (its 99th-percentile run is near the median): the
                # candidate's own values, whose fixture rows exist, are the run that shows sameness (scenario_bind.py)
                known["heavy"] = {"params": dict(c.get("params") or {}), "production": {}, "basis": "own_values"}
            if (profile.get("param_overrides") or {}).get(c["finding"]):
                c = {**c, "params": fidelity.params_of(c, profile)}     # the fit gave this query values of its own
            emptied = any(e.get("empty") and e["finding"] == c["finding"] for e in result.get("empty_runs") or [])
            if hasattr(sb, "bound_memory"):
                sb.bound_memory(f"before {c['finding']}")     # memory kept by the queries before: given back when high
            measured = bench_candidate(sb, c, runs, log, tell, **known, **({"typical_empty": True} if emptied and known else {}))
            notes = sandbox_notes(c, tables)
            if notes:
                measured["sandbox_notes"] = notes
            grow = capped_factor(c, tables)
            if grow > 1.0:
                measured["byte_capped_factor"] = grow       # the floor is judged at the uncapped size (blockers.py)
            for key in ("time_window",):
                if c.get(key):
                    measured[key] = c[key]
            if (c.get("observed") or {}).get("profile_basis"):
                measured["profile_basis"] = c["observed"]["profile_basis"]      # per table: agent profile or catalog only
            findings.append(measured)
        except SandboxError as lost:
            # One query took the server down. That is this candidate's result, not the end of the run:
            # start the server again (the loaded data is kept) and go on with the next candidate.
            # Both steps go through the sandbox, so every engine recovers the same way.
            why = sb.revive()
            for v in c["variants"]:
                sb.undo_setup(v.get("setup_sql") or [])
            error = f"the sandbox server stopped while running this candidate ({why or 'connection lost'}: {str(lost)[:200]}); it was started again"
            findings.append({"finding": c["finding"], "baseline": Measurement(ok=False, error=error).to_dict(), "variants": [],
                             "sandbox_restarted": True})
            result["sandbox_restarts"] = result.get("sandbox_restarts", 0) + 1
            log(f"{c['finding']}: [red]{error}[/red]")
            tell("baseline", f"{c['finding']} stopped the sandbox", {"finding": c["finding"], "ok": False, "sandbox_restarted": True,
                                                                   "variants": len(c["variants"])})
        except Exception as e:      # noqa: BLE001 -- one candidate CodeCop could not handle is its own result, not the end of the run
            from . import crashlog
            fid = crashlog.fault(f"bench {c['finding']}", e)
            error = f"could not be judged: internal error {fid}: {type(e).__name__}: {e}"[:400]
            for v in c.get("variants") or []:
                try:
                    sb.undo_setup(v.get("setup_sql") or [])
                except Exception:       # noqa: BLE001
                    pass
            findings.append({"finding": c["finding"], "baseline": Measurement(ok=False, error=error).to_dict(), "variants": [],
                             "could_not_judge": error, "internal_error": fid})
            log(f"{c['finding']}: [red]{error}[/red]")
            tell("baseline", f"{c['finding']} could not be judged", {"finding": c["finding"], "ok": False, "variants": len(c["variants"])})
    return findings


GROUP_LOADS = True          # setting group_loads under [bench]: tables no candidate reads together are loaded group by group
MAX_CANDIDATE_S = 1800.0    # setting max_candidate_s under [bench]: one candidate's variants stop after this long (0: no cap)
# Before any group was measured, a group is planned at this many bytes of memory per planned byte of its tables, on top of
# what a fresh server holds (setting memory_per_planned_byte under [bench]). A loaded table at rest holds little memory;
# what a group needs is its loads and its queries, and those grow with the tables it holds.
MEMORY_PER_PLANNED_BYTE = 1.0


def plan_groups(rank: dict, related: dict, planned_rows: dict[str, int], by_name: dict, row_bytes: dict, realism: tuple,
                settings: dict, together: list[set[str]] | None = None) -> list[dict]:
    """The candidates in groups that share no table: [{findings, tables, units}], the largest (by planned bytes) first.

    Two candidates that read one table, or tables tied by a relation (relations.py: a child follows its parent's rows),
    are in one group. With `group_loads` off (setting under [bench]) everything is one group, as before.

    `units`: the parts a group may be split into when it does not fit the memory (take_group): one per set of candidates
    that read the same tables, each with the tables it needs (its own and the parents they follow); candidates that must
    run together (`together`: the members of a scan group) are in one unit. Ties between candidates are transitive, so one
    group can hold dozens of tables; a unit holds only what its candidates read."""
    cands = list(rank["candidates"])
    defined = {d["name"] for d in rank["table_definitions"]}
    parents: dict[str, set[str]] = {}
    for rel in (related or {}).get("relations") or []:
        if rel.get("table") in defined and rel.get("parent") in defined:
            parents.setdefault(rel["table"], set()).add(rel["parent"])

    def needs(names: set[str]) -> set[str]:
        out, todo = set(), list(names)
        while todo:
            t = todo.pop()
            if t not in out:
                out.add(t)
                todo += sorted(parents.get(t) or ())
        return out

    def units_of(findings: set[str]) -> list[dict]:
        units: list[dict] = []
        for c in cands:
            if c["finding"] not in findings:
                continue
            key = tuple(sorted(needs({t for t in c.get("tables") or [] if t in defined})))
            u = next((x for x in units if x["key"] == key), None)
            if u is None:
                u = {"key": key, "findings": set(), "tables": set(key)}
                units.append(u)
            u["findings"].add(c["finding"])
        for members in together or []:
            hit = [u for u in units if u["findings"] & members]
            for u in hit[1:]:
                hit[0]["findings"] |= u["findings"]
                hit[0]["tables"] |= u["tables"]
                units.remove(u)
        units.sort(key=lambda u: (sorted(u["tables"]), sorted(u["findings"])))   # units that share tables side by side
        return [{"findings": u["findings"], "tables": u["tables"]} for u in units]

    if settings.get("group_loads") is False or not cands or not rank["table_definitions"]:
        everything = {c["finding"] for c in cands}
        return [{"findings": everything, "tables": set(defined), "units": units_of(everything)}]
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        parent[find(a)] = find(b)

    for c in cands:
        names = [t for t in c.get("tables") or [] if t in defined] or [f"(none):{c['finding']}"]
        for t in names[1:]:
            union(names[0], t)
        find(names[0])
    for child, ps in parents.items():
        for p in ps:
            union(child, p)
    groups: dict[str, dict] = {}
    for c in cands:
        names = [t for t in c.get("tables") or [] if t in defined] or [f"(none):{c['finding']}"]
        g = groups.setdefault(find(names[0]), {"findings": set(), "tables": set()})
        g["findings"].add(c["finding"])
        g["tables"] |= {t for t in names if t in defined}
    for d in rank["table_definitions"]:           # a definition no candidate reads (a relation's parent) joins its group
        root = find(d["name"])
        if root in groups:
            groups[root]["tables"].add(d["name"])
    for g in groups.values():
        g["units"] = units_of(g["findings"])
    out = sorted(groups.values(), key=lambda g: -group_bytes(g["tables"], planned_rows, by_name, row_bytes, realism))
    return out or [{"findings": set(), "tables": set(), "units": []}]


def group_bytes(tables, planned_rows: dict[str, int], by_name: dict, row_bytes: dict, realism: tuple) -> int:
    """Bytes the planned rows of these tables take (on disk, as sizing estimates them)."""
    return int(sum(planned_rows.get(n, 0) * (row_bytes.get(n) or estimated_row_bytes(by_name[n]["columns"], realism, by_name[n].get("fixtures")))
                   for n in tables if n in by_name))


def group_memory(tables, ratio: float, fresh: int, planned_rows: dict, by_name: dict, row_bytes: dict, realism: tuple) -> int:
    """The memory a group is planned to need: a fresh server's, and `ratio` bytes per planned byte of its tables."""
    return int(fresh + ratio * group_bytes(tables, planned_rows, by_name, row_bytes, realism))


def EMPTY_GROUP() -> dict:
    """The one load group of a run with no candidate (a follow-up proof whose members need no statement): nothing to load,
    the hooks still run. A group, like plan_groups' (it was a bare list, which take_group could not read)."""
    return {"findings": set(), "tables": set(), "units": []}


def take_group(pending: list[dict], ratio: float | None, sb, planned_rows: dict, by_name: dict, row_bytes: dict, realism: tuple,
               settings: dict) -> tuple[dict, list[dict], int | None]:
    """The next group to load, never planned above the memory budget (`group_memory_share`, default the load's
    load_memory_share, of the server's memory limit now: the limit follows the host's free memory).

    A group is planned to need a fresh server's memory plus `ratio` per planned byte of its tables (measured on the groups
    so far: their peak above a fresh server per planned byte; `memory_per_planned_byte` before any). A group that does not
    fit is split by its units (plan_groups): the first units that fit load now, the rest are the next group (bench.run
    keeps the tables they share loaded). A unit that alone does not fit gets `row_factor`: its tables' rows are scaled
    down to fit, and each such table says so. Groups after a group that fits join it while they fit.
    Returns (group, the rest, the budget in bytes or None)."""
    first, rest = pending[0], pending[1:]
    budget = None
    if hasattr(sb, "_load_memory_budget"):
        share = settings.get("group_memory_share")
        if hasattr(sb, "wait_for_memory"):
            sb.wait_for_memory()        # a host that other containers hold: some of its memory back before planning
        base = sb.plan_memory_budget() if hasattr(sb, "plan_memory_budget") else sb._load_memory_budget()
        if share is not None and getattr(sb, "load_memory_share", 0):
            base = int(base / sb.load_memory_share * min(max(float(share), 0.05), 0.95))
        budget = base or None
    fresh = int(getattr(sb, "fresh_resident", 0) or 0)
    per = ratio if ratio is not None else float(settings.get("memory_per_planned_byte") or MEMORY_PER_PLANNED_BYTE)

    def need(tables) -> int:
        return group_memory(tables, per, fresh, planned_rows, by_name, row_bytes, realism)

    group = {"findings": set(first["findings"]), "tables": set(first["tables"]), "units": list(first.get("units") or [])}
    if budget and need(group["tables"]) > budget and len(group["units"]) > 1:
        took, left = [], []
        tables: set[str] = set()
        for u in group["units"]:
            if not took or (not left and need(tables | u["tables"]) <= budget):
                took.append(u)
                tables |= u["tables"]
            else:
                left.append(u)
        if left:
            rest = [{"findings": set().union(*(u["findings"] for u in left)), "tables": set().union(*(u["tables"] for u in left)),
                     "units": left, "split_from": True}] + rest
            group = {"findings": set().union(*(u["findings"] for u in took)), "tables": tables, "units": took, "split": True}
    if budget and need(group["tables"]) > budget:
        planned = group_bytes(group["tables"], planned_rows, by_name, row_bytes, realism)
        group["row_factor"] = max(min((budget - fresh) / max(per * planned, 1.0), 1.0), 0.01) if planned else 1.0
        return group, rest, budget
    if not rest or not budget or ratio is None or group.get("split"):
        return group, rest, budget
    left = []
    for g in rest:
        joined = group["tables"] | g["tables"]
        if not g.get("split_from") and need(joined) <= budget:
            group["findings"] |= g["findings"]
            group["tables"] = joined
            group["units"] = list(group.get("units") or []) + list(g.get("units") or [])
        else:
            left.append(g)
    return group, left, budget


def blocked_by(cand: dict, tables: list[dict]) -> dict | None:
    """Why this candidate can not be measured: one of the tables it reads was not built. None when all of them were.

    {reason: "table_not_built", tables: [{table, error}], detail}. A table with no entry (a name the definitions do
    not have) is left to the baseline: the server then says which relation is missing."""
    held = cand.get("held_back")
    if held:
        # found before the sandbox was built (definitions.complete): the query reads a column no definition has
        return {"reason": held.get("reason") or "definition_incomplete", "tables": [],
                "detail": "Not benchmarked: " + (held.get("detail") or "its table definition is incomplete")}
    by_name = {t["name"].replace('"', "").lower(): t for t in tables}
    bad = []
    for name in cand.get("tables") or []:
        t = by_name.get(name.replace('"', "").lower())
        if t is not None and not t.get("ok"):
            bad.append({"table": t["name"], "error": (t.get("error") or "not built")[:600]})
    if not bad:
        return None
    detail = "; ".join(f"table {b['table']} could not be built in the sandbox: {' '.join(b['error'].split())[:300]}" for b in bad)
    return {"reason": "table_not_built", "tables": bad, "detail": "Not benchmarked: " + detail}


def capped_factor(cand: dict, tables: list[dict]) -> float:
    """How many times larger the most cut of this candidate's tables would have been without the byte cap (1.0: none)."""
    wanted = {n.replace('"', "").lower() for n in cand.get("tables") or []}
    out = 1.0
    for t in tables:
        cap = t.get("byte_capped") or {}
        if t["name"].replace('"', "").lower() in wanted and cap.get("capped_rows"):
            out = max(out, float(cap.get("uncapped_rows") or 0) / max(float(cap["capped_rows"]), 1.0))
    return round(out, 4)


def sandbox_notes(cand: dict, tables: list[dict]) -> list[str]:
    """What about the sandbox's copy of this candidate's tables differs from the definition in a way that can move a
    verdict: an index that could not be built (a variant that adds it back would "win"), an invariant that was not kept."""
    wanted = {n.replace('"', "").lower() for n in cand.get("tables") or []}
    out = []
    for t in tables:
        if t["name"].replace('"', "").lower() not in wanted:
            continue
        out += [f"{t['name']}: {x}" for x in t.get("indexes_left_out") or []]
        if t.get("byte_capped"):
            from .sizecap import note as cap_note
            out.append(cap_note(t["name"], t["byte_capped"]))
        out += [f"{t['name']}.{r['column']} was not made to follow {r['parent']}: {r['reason']}" for r in t.get("relations") or []
                if not r.get("enforced")]
        out += [f"{t['name']}.{r['column']}: {r['orphans'] + r['mismatched']:,} rows do not agree with {r['parent']}"
                for r in t.get("relations") or [] if r.get("enforced") and (r.get("orphans") or r.get("mismatched"))]
    return out


def summary(result: dict) -> dict:
    """Counts at the largest scale: what was measured and what was not. `nothing_benchmarked` is true when there were
    candidates and not one baseline ran: the run has no result, and the command exits non-zero."""
    scales = result.get("scales") or []
    findings = scales[-1]["findings"] if scales else []
    tables = scales[-1]["tables"] if scales else []
    ok = sum(1 for f in findings if (f.get("baseline") or {}).get("ok"))
    skipped = sum(1 for f in findings if f.get("not_benchmarked"))
    # classed before anything ran (a part only known at run time): neither a failure nor a reason to say nothing ran
    run_time = sum(1 for f in findings if (f.get("not_benchmarked") or {}).get("reason") == blockers_mod.RUNTIME_TEXT)
    unjudged = sum(1 for f in findings if f.get("could_not_judge"))
    return {"candidates": len(findings), "benchmarked": ok, "not_benchmarked": skipped, "baseline_failed": len(findings) - ok - skipped,
            **({"known_at_run_time": run_time} if run_time else {}), **({"could_not_judge": unjudged} if unjudged else {}),
            "tables": len(tables), "tables_not_built": sum(1 for t in tables if not t.get("ok")),
            "nothing_benchmarked": len(findings) > run_time and ok == 0}
