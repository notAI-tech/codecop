"""Measure first, ask last: which statements the free measurement flags, so `[scan] ask = "flagged"` asks the model only
about those.

The free pass (baseline.py + bench.py) already ran every statement that can run on the sandbox's test data, with its
plan. A statement is flagged by plain rules on that measurement, each scale-free (a share of the table, not bytes, since
the sandbox's tables are far smaller than production's):

  measured_problem  the first look left it blocked (a problem with no fix yet)
  reads_share       it reads at least `flag_read_share` of a table of at least `flag_min_table_rows` rows and returns
                    less than `flag_returns_share` of what it reads (a statement that returns what it reads reads it by
                    design: no index reads less)
  no_index_use      a full scan with a filter on such a table (PostgreSQL Seq Scan with a filter; ClickHouse every granule)
  large_sort        a sort or hash of at least `flag_sort_rows` rows, or a sort that spilled
  unbounded         no LIMIT, not a lone aggregate, and at least `flag_unbounded_rows` rows returned
  loop              inside a loop and reading at least `flag_loop_rows` rows a call

A statement the pass measured with none of these is "measured, nothing flagged": with ask = "flagged" the model is not
asked about it (coverage counts it). A statement the pass could not measure is asked as before: nothing measured says it
is cheap. A statement whose free pass already proved a fix (`fixed`) needs no question either.

Settings under `[scan]` (multi.SCAN_DEFAULTS): ask, flag_min_table_rows, flag_read_share, flag_returns_share,
flag_sort_rows, flag_unbounded_rows, flag_loop_rows. Pure: reads the out dir's files, writes nothing but ask_flags.json.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

FILE = "ask_flags.json"
# the answer "no cheaper same-output form exists" to a flagged statement: a rejection `other` whose detail starts so is
# "nothing to gain" with that reason (blockers.rejection_outcome), never "Problem found, no fix yet"
NONE_EXISTS = "no cheaper form:"
MODES = ("all", "flagged")
RULES = ("measured_problem", "reads_share", "no_index_use", "large_sort", "unbounded", "loop")
DEFAULTS = {"flag_min_granules": 8, "flag_min_table_rows": 1000, "flag_read_share": 0.2, "flag_returns_share": 0.5, "flag_sort_rows": 10000,
            "flag_unbounded_rows": 10000, "flag_loop_rows": 100}
LIMIT = re.compile(r"\bLIMIT\b|\bFETCH\s+(FIRST|NEXT)\b|\bTOP\s*\(?\d", re.I)
LONE_AGGREGATE = re.compile(r"^\s*SELECT\s+(COUNT|SUM|MIN|MAX|AVG|EXISTS)\s*\(", re.I)
SORT_NODE = re.compile(r"(?:Sort|HashAggregate|Hash)\s+\(rows=(\d+)")
CH_READ = re.compile(r"ReadFromMergeTree \(([^)]+)\)")
CH_GRANULES = re.compile(r"Granules:\s*(\d+)/(\d+)")
CH_PARTS = re.compile(r"Parts:\s*(\d+)/(\d+)")
# a share rule that tripped where the test data cannot show pruning (every row inside the statement's filters, or one
# granule a part): "not measurable for pruning", a coverage reason; the statement is asked as an unmeasured one is
INSIDE_FILTERS = "test_data_inside_filters"


def mode_of(scan_cfg: dict | None) -> str:
    m = str((scan_cfg or {}).get("ask") or "flagged").strip().lower()
    return m if m in MODES else "flagged"


def settings_of(scan_cfg: dict | None) -> dict:
    out = dict(DEFAULTS)
    for k in DEFAULTS:
        v = (scan_cfg or {}).get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            out[k] = v
    return out


def _load(path: Path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def _short(name: str) -> str:
    return str(name or "").replace('"', "").replace("`", "").split(".")[-1]


def pruning_can_show(granules: int, parts: int, cfg: dict | None = None) -> bool:
    """ClickHouse: whether a read of a table's test data could show a key pruning at all. Only with at least
    `flag_min_granules` granules and several per part: one granule a part reads "8 of 8" whatever the key. The one
    precondition for a read share as evidence (here, and against a review's "a key already serves it": sceptic.py)."""
    s = {**DEFAULTS, **(cfg or {})}
    return granules >= float(s["flag_min_granules"]) and (not parts or granules >= 2 * parts)


def measure_flags(m: dict, table_rows: dict[str, int], engine: str, *, sql: str = "", in_loop: bool = False,
                  cfg: dict | None = None) -> list[str]:
    """The rules a baseline measurement (engines Measurement.to_dict) trips; [] when it trips none. Pure."""
    s = {**DEFAULTS, **(cfg or {})}
    out: list[str] = []
    read, returned = int(m.get("read_rows") or 0), int(m.get("result_rows") or 0)
    by_design = returned >= float(s["flag_returns_share"]) * max(1, read)
    explain = m.get("explain") or ""
    share, big, full_scan, sort_rows = 0.0, 0, False, 0
    selective = True        # the test data holds rows the statement's filters exclude, so reading less could show
    if engine == "clickhouse":
        sizes = [int(table_rows.get(_short(t)) or 0) for t in CH_READ.findall(explain)]
        big = max(sizes, default=0)
        share = read / sum(sizes) if sum(sizes) else 0.0
        tm, sm = int(m.get("total_marks") or 0), int(m.get("selected_marks") or 0)
        full_scan = bool(tm >= 2 and sm == tm and read > 2 * max(1, returned))
        sort_rows = read if re.search(r"\bSorting\b|MergeSorting", explain) else 0
        granules = sum(int(b) for _, b in CH_GRANULES.findall(explain)) or tm
        parts = sum(int(b) for _, b in CH_PARTS.findall(explain))
        selective = pruning_can_show(granules, parts, s)
    else:
        for sc in m.get("scans") or []:
            n = int(table_rows.get(_short(sc.get("relation"))) or 0)
            if n <= 0:
                continue
            big = max(big, n)
            share = max(share, ((sc.get("rows") or 0) + (sc.get("removed") or 0)) / n)
            if sc.get("node") == "Seq Scan" and (sc.get("filter") or sc.get("removed")):
                full_scan = True
            if n >= float(s["flag_min_table_rows"]) and (sc.get("filter") or sc.get("cond")) and not sc.get("removed") \
                    and (sc.get("rows") or 0) >= n:
                selective = False       # its filter kept every row of the table: the test data sits inside it
        sort_rows = max((int(x) for x in SORT_NODE.findall(explain)), default=0)
    large = big >= float(s["flag_min_table_rows"])
    share_rule = large and share >= float(s["flag_read_share"]) and not by_design
    scan_rule = large and full_scan and not by_design
    if (share_rule or scan_rule) and not selective:
        out.append(INSIDE_FILTERS)          # not evidence: said as a coverage reason, never a flag
    else:
        out += (["reads_share"] if share_rule else []) + (["no_index_use"] if scan_rule else [])
    if sort_rows >= float(s["flag_sort_rows"]) or m.get("temp_blocks") or m.get("spill_bytes"):
        out.append("large_sort")
    if sql and not LIMIT.search(sql) and not LONE_AGGREGATE.search(sql) and returned >= float(s["flag_unbounded_rows"]):
        out.append("unbounded")
    if in_loop and read >= float(s["flag_loop_rows"]):
        out.append("loop")
    return out


def compute(out_dir: Path, inventory: dict | None = None, scan_cfg: dict | None = None) -> dict:
    """Per call site of the free pass's statements: {site id: {state: flagged|unflagged|solved|not_measured, flags, finding}}
    and the counts. A site several statements share takes the strongest state (flagged > not_measured > solved >
    unflagged): a site is left out only when everything measured there is unflagged."""
    out_dir = Path(out_dir)
    cfg = settings_of(scan_cfg)
    bench = _load(out_dir / "bench.json") or {}
    base = _load(out_dir / "baseline.json") or {}
    inv = inventory if inventory is not None else (_load(out_dir / "inventory.json") or {})
    sites = {s.get("id"): s for s in inv.get("call_sites") or [] if s.get("id")}
    engine = bench.get("engine") or base.get("engine") or ""
    measured: dict[str, tuple[dict, dict]] = {}
    for sc in sorted(bench.get("scales") or [], key=lambda x: float(x.get("fraction") or 0)):     # the largest scale last wins
        rows = {_short(t.get("name")): int(t.get("rows") or 0) for t in sc.get("tables") or [] if t.get("ok", True)}
        for f in sc.get("findings") or []:
            if (f.get("baseline") or {}).get("ok"):
                measured[f.get("finding")] = (f["baseline"], rows)
    outcomes = bench.get("outcomes") or {}
    order = {"flagged": 4, "not_measured": 3, "not_measurable": 2, "solved": 1, "unflagged": 0}
    by_site: dict[str, dict] = {}
    counts = {"statements": 0, "measured": 0, "flagged": 0, "unflagged": 0, "solved": 0, "not_measured": 0, "not_measurable": 0}
    rules = {r: 0 for r in RULES}
    for st in base.get("statements") or []:
        fid = st.get("finding")
        sids = [str(x) for x in st.get("site_ids") or []]
        if not fid or not sids:
            continue
        counts["statements"] += 1
        o = outcomes.get(fid) or {}
        site = sites.get(sids[0]) or {}
        if o.get("state") == "fixed":
            state, fl = "solved", []
        elif fid not in measured:
            state, fl = "not_measured", []
        else:
            m, rows = measured[fid]
            fl = (["measured_problem"] if o.get("state") == "blocked" else []) + measure_flags(
                m, rows, engine, sql=site.get("sql") or "", in_loop=any((sites.get(i) or {}).get("in_loop") for i in sids), cfg=cfg)
            # a "problem" measured where the data cannot show pruning stands on the same read share: not evidence either
            real = [f for f in fl if f != INSIDE_FILTERS and not (INSIDE_FILTERS in fl and f == "measured_problem")]
            state = "flagged" if real else ("not_measurable" if fl else "unflagged")
            fl = real or fl
        counts[state] += 1
        counts["measured"] += state in ("flagged", "unflagged", "solved", "not_measurable")
        for r in fl:
            rules[r] = rules.get(r, 0) + 1
        for sid in sids:
            got = by_site.get(sid)
            if got is None or order[state] > order[got["state"]]:
                by_site[sid] = {"state": state, "flags": fl, "finding": fid}
    return {"engine": engine, "settings": cfg, "counts": counts, "rules": rules, "sites": by_site}


def save(out_dir: Path, doc: dict, asked: dict | None = None) -> None:
    """ask_flags.json, with what the queue did (asked / left out) when given."""
    if asked is not None:
        doc = {**doc, "asked": asked}
    (Path(out_dir) / FILE).write_text(json.dumps(doc, indent=1))


def leave_out(doc: dict, site_ids) -> dict[str, str]:
    """{site id: why} for the sites ask = "flagged" does not ask about: measured with nothing flagged, or fixed free."""
    out = {}
    for sid in site_ids:
        got = (doc.get("sites") or {}).get(sid)
        if not got:
            continue
        if got["state"] == "unflagged":
            out[sid] = f"measured, nothing flagged ({got['finding']})"
        elif got["state"] == "solved":
            out[sid] = f"fixed in the free pass ({got['finding']})"
    return out


def line(doc: dict | None) -> str:
    """One compact line for the coverage: measured, flagged, asked, not measured."""
    if not doc:
        return ""
    c, a = doc.get("counts") or {}, doc.get("asked") or {}
    parts = [f"{c.get('measured', 0)} of {c.get('statements', 0)} statements measured",
             f"{c.get('flagged', 0)} flagged", f"{c.get('unflagged', 0)} nothing flagged"]
    if a:
        parts.append(f"{a.get('asked', 0)} asked, {a.get('left_out', 0)} not asked")
    if c.get("not_measured"):
        parts.append(f"{c['not_measured']} not measured (asked as before)")
    if c.get("not_measurable"):
        parts.append(f"{c['not_measurable']} not measurable for pruning: test data inside their filters (asked as before)")
    return "; ".join(parts)
