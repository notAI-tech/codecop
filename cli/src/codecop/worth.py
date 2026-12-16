"""Whether a verified win is worth doing, and whether it is a fix of its own.

The sandbox verifies that a variant returns the same rows and reads less. That alone does not make it worth a change:

  negligible       ("Low value fix") the saving at the size the table plausibly reaches is under `negligible_saved_ms`
                   per run (sub-millisecond by default), or the
                   variant still reads and takes most of what the baseline did (a constant-factor gain: at most
                   1 - `negligible_kept_share` of both the rows read and the time). The plausible size is the real
                   catalog's row count when a database was pulled, else the profile's estimate; the saving measured at
                   the largest scale is carried to it along the measured growth of the baseline between the two scales
                   (its rows read against the table's rows), never further than `projection_max_factor` times the rows,
                   and not at all when only one size was measured; or it runs rarely: on a schedule, or behind a rate
                   limit per caller (the agent's frequency note "rate limited N/hour"), and saves under
                   `negligible_scheduled_s_per_day` a day. State nothing_to_gain, reason `negligible_gain` ("Low value
                   fix"), with the numbers. Never counted as Fixed or in the headline wins.
  rare path        ("Low value fix: rare path") every place it runs from is a rare path (rarepath.py: a command-line or
                   startup entry point, migration or script code, an admin route, a cleanup or data-erasure job) and it
                   saves under `rare_path_saved_ms` per run. State nothing_to_gain, reason `rare_path`.
  already indexed  ("Low value fix", reason already indexed) the proposed index is one the repository already defines:
                   the same table, and its key columns are the leading columns of an existing index of any name (INCLUDE
                   columns, a predicate and the direction aside); or it extends one (an existing index's key columns are
                   all among the proposed key's) and the variant still reads at least `negligible_kept_share` of the
                   baseline's rows: the existing index already finds those rows, the new one only saves a sort or heap
                   visits on them. State nothing_to_gain, reason `already_indexed`.
  doubtful         the proposed index holds range or sort columns of one table only, while the statement narrows its
                   rows by an equality on another, joined table (a tenant or parent key): the index reads every
                   tenant's rows in the range, and generated data with one dominant tenant cannot show how many share
                   it in production. State not_judged, reason `index_ignores_other_filters`, never Fixed.
  slower           the variant reads less by the deciding measure (pages, bytes) and takes longer than the statement
                   at the largest scale, over `slower_time_ratio`: no gain, state blocked, reason `no_variant_reads_less`
                   with `evidence.slower`; status unverified. Never "Verified, negligible".
  same fix         two proposals of one index (a permutation of the same columns, a covering twin, one a prefix of the
                   other): one fix. Statement findings whose index another finding's index serves as a prefix are call
                   sites of that fix (`same_fix_as`); advisor suggestions keep the one that serves the most statements at
                   the least insert cost (advisor_worth.py).

The insert side of an index is weighed by how busy its table is with inserts (`write_class`): a busy table (many rows
by the size estimate or the real catalog, or written in a loop) keeps or tightens the insert-time limit
(`insert_cost_hot_factor`), a quietly written one (few rows, or no insert site) loosens it (`insert_cost_rare_factor`),
and the finding says which, with its insert sites and where they are reached from. Thresholds are `[blockers]` settings of codecop.toml (blockers.DEFAULTS).
"""

from __future__ import annotations

import math
import re

NEGLIGIBLE = "negligible_gain"
ALREADY = "already_indexed"
RARE = "rare_path"
SAME = "same_as_another"
SLOWER = "slower"
SLOWER_TIME_RATIO = 1.2     # [blockers] slower_time_ratio: a "win" whose time at the largest scale is over this times the statement's is no gain
DOUBTFUL = "index_ignores_other_filters"
LOW_VALUE = "Low value fix"     # the one name of a verified fix not worth doing (report, bundle, console, API, MCP, CLI)
WORDS = {NEGLIGIBLE: LOW_VALUE, ALREADY: f"{LOW_VALUE}: already indexed", RARE: f"{LOW_VALUE}: rare path", SAME: "Same fix as another finding"}
RATE_LIMIT = re.compile(r"rate[- ]?limit(?:ed)?\D{0,12}?(\d+)\s*(?:/|per|an?|every)\s*(s(?:ec(?:ond)?)?|m(?:in(?:ute)?)?|h(?:our)?|d(?:ay)?)\b", re.I)
PER_DAY = {"s": 86400, "m": 1440, "h": 24, "d": 1}
INDEX_KINDS = {"index", "btree_index", "covering_index", "partial_index", "expression_index"}
HOT_ORIGINS = {"http", "consumer", "rpc", "graphql", "websocket", "grpc", "workflow", "activity", "handler", "route"}


def _num(x) -> float:
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


def short(name) -> str:
    return str(name or "").replace('"', "").replace("`", "").split(".")[-1].lower()


def _norm_col(c) -> str:
    text = c if isinstance(c, str) else (c.get("column") or c.get("text") or "") if isinstance(c, dict) else str(c)
    text = re.sub(r"\s+(?:ASC|DESC)(?:\s+NULLS\s+(?:FIRST|LAST))?\s*$", "", str(text), flags=re.I)
    text = re.sub(r"\s+", "", text.replace('"', "").replace("`", "")).lower()
    while text.startswith("((") and text.endswith("))"):
        text = text[1:-1]
    return text


def index_key(ix: dict | None) -> dict | None:
    """{table, columns, include, where, method} of a proposed or existing index, normalized; None without columns."""
    if not isinstance(ix, dict):
        return None
    cols = [_norm_col(c) for c in ix.get("columns") or [] if _norm_col(c)]
    if not cols and ix.get("expr"):
        cols = [_norm_col(p) for p in str(ix["expr"]).split(",") if p.strip()]
    if not cols:
        return None
    return {"table": short(ix.get("table")), "columns": cols, "include": sorted(_norm_col(c) for c in ix.get("include") or []),
            "where": re.sub(r"\s+", " ", str(ix.get("where") or "")).strip().lower(), "method": str(ix.get("method") or "btree").lower()}


def served_by(key: dict, existing: dict) -> bool:
    """`existing` already serves what `key` would: same method, its key starts with all of key's columns, and it is not a
    partial index of another predicate."""
    if not key or not existing or key["method"] != existing["method"]:
        return False
    if existing["where"] and existing["where"] != key["where"]:
        return False
    return existing["columns"][:len(key["columns"])] == key["columns"]


def extends(key: dict, existing: dict) -> bool:
    """`key` extends `existing`: the same table and method, and every key column of the existing index is one of key's
    (fewer of them): the existing index already narrows the read by those columns."""
    if not key or not existing or key["method"] != existing["method"] or key["table"] != existing["table"]:
        return False
    if existing["where"] and existing["where"] != key["where"]:
        return False
    return len(existing["columns"]) < len(key["columns"]) and set(existing["columns"]) <= set(key["columns"])


def existing_indexes(f: dict, inventory: dict | None = None) -> list[dict]:
    """The indexes the repository defines on the finding's tables: the sandbox definition's (finding access) and the
    inventory's (migrations, ORM models), each {name, key}."""
    out = []
    for a in f.get("access") or []:
        for ix in a.get("indexes") or []:
            if ix.get("primary") and len(ix.get("columns") or []) <= 1 and str((ix.get("columns") or [""])[0]).lower() == "id":
                pass
            k = index_key({**ix, "table": a.get("table")})
            if k and not str(ix.get("name") or "").lower().startswith("codecop_"):
                out.append({"name": ix.get("name"), "key": k, "from": "definition"})
    tables = {short(t) for t in f.get("tables") or []}
    for t in (inventory or {}).get("tables") or []:
        if short(t.get("name")) not in tables or t.get("test_only"):
            continue
        for ix in t.get("indexes") or []:
            k = index_key({**ix, "table": t.get("name")})
            if k:
                out.append({"name": ix.get("name"), "key": k, "from": "repository", "at": ix.get("at")})
        pk = [c.strip().strip('"`') for c in str(t.get("primary_key") or "").split(",") if re.fullmatch(r"\s*[\"`]?\w+[\"`]?\s*", c)]
        if len(pk) > 1 and not t.get("engine"):      # a composite primary key is an index the sandbox listing may not name
            k = index_key({"columns": pk, "table": t.get("name")})
            if k:
                out.append({"name": f"{short(t.get('name'))}_pkey", "key": k, "from": "repository", "at": (t.get("defined_at") or [""])[0]})
    return out


def proposed_index(v: dict | None) -> dict | None:
    if not v or v.get("kind") not in INDEX_KINDS:
        return None
    ix = v.get("new_index") if isinstance(v.get("new_index"), dict) else None
    if ix is None:
        from .access_postgres import new_index
        ix = new_index([s for s in v.get("setup_sql") or [] if isinstance(s, str)])
    return index_key(ix) if ix else None


def win_variant(f: dict) -> dict | None:
    return next((v for v in f.get("variants") or [] if isinstance(v, dict) and v.get("verdict") == "win"), None)


def rows_kept(f: dict) -> float | None:
    """The variant's rows read over the baseline's at the largest scale both ran (None when not measured)."""
    v = win_variant(f)
    scales = [s for s in (v or {}).get("scales") or [] if (s.get("baseline") or {}).get("ok") and (s.get("variant") or {}).get("ok")]
    if not scales:
        return None
    b, a = _num(scales[-1]["baseline"].get("read_rows")), _num(scales[-1]["variant"].get("read_rows"))
    return a / b if b else None


def other_filters(sql: str, key: dict) -> list[str] | None:
    """The equality filters on other tables a statement narrows by when `key` (an index of one table) holds none of its
    own table's equality columns: ["traces.project_id"], else None. The index then reads every row of the range whatever
    those filters keep."""
    if not sql or not key:
        return None
    try:
        from . import advisor as A
        tree, _ = A.parse(sql)
        names = {short(t.name) for t in tree.find_all(A.exp.Table)} if tree is not None else set()
        reads = A.reads_of(tree, {n: set() for n in names if n})
    except Exception:       # noqa: BLE001 -- a statement the parser does not take is judged as it was
        return None
    mine = [r for r in reads if r.table == key["table"]]
    others = [r for r in reads if r.table != key["table"]]
    if not mine or not others:
        return None
    eq_mine = {c.lower() for r in mine for c in list(r.eq) + list(r.in_)}
    if eq_mine & set(key["columns"]):
        return None
    joined = any(r.joins for r in mine)
    got = sorted({f"{r.table}.{c}" for r in others for c, how in r.eq.items() if how == "param" and not c.startswith("expr:")})
    return got if joined and got else None


# ---- materiality --------------------------------------------------------------------------------------------------

def _growth(points: list[tuple[float, float]]) -> float | None:
    """The exponent of y against x between the smallest and the largest point (y ~ x^e), clamped to [0, 1]; None when the
    two sizes are too close to tell or a value is missing."""
    pts = [(x, y) for x, y in points if x > 0 and y > 0]
    if len(pts) < 2:
        return None
    (x0, y0), (x1, y1) = pts[0], pts[-1]
    if x1 < x0 * 1.5:
        return None
    return max(0.0, min(1.0, math.log(y1 / y0) / math.log(x1 / x0)))


def judge_statement(f: dict, table_rows: list[dict[str, int]], plausible: dict[str, tuple[int, str]], settings: dict,
                    endpoints: dict | None = None) -> dict | None:
    """The materiality of a finding's verified win: {negligible, why, ...numbers}; None when there is no win measured.

    `table_rows`: rows per table at each measured scale (smallest first). `plausible`: table -> (rows, where from)."""
    v = win_variant(f)
    scales = [s for s in (v or {}).get("scales") or [] if (s.get("baseline") or {}).get("ok") and (s.get("variant") or {}).get("ok")]
    if not v or not scales:
        return None
    last = scales[-1]
    b, a = last["baseline"], last["variant"]
    before, after = _num(b.get("duration_ms")), _num(a.get("duration_ms"))
    if before <= 0:
        return None         # no time was measured: nothing to weigh the saving with
    saved = max(before - after, 0.0)
    rr = (_num(a.get("read_rows")) / _num(b.get("read_rows"))) if _num(b.get("read_rows")) else None
    tr = (after / before) if before else None
    tables = [short(t) for t in f.get("tables") or []]
    sizes = table_rows[-len(scales):] if len(table_rows) >= len(scales) else table_rows
    biggest = max(tables, key=lambda t: (sizes[-1] if sizes else {}).get(t, 0), default="") if tables else ""
    rows = [int((s or {}).get(biggest, 0)) for s in sizes] if biggest else []
    rows_l = rows[-1] if rows else 0
    out = {"table": biggest, "at_rows": rows_l, "before_ms": round(before, 3), "after_ms": round(after, 3), "saved_ms": round(saved, 3),
           "rows_read": [int(_num(b.get("read_rows"))), int(_num(a.get("read_rows")))],
           "bytes_read": [int(_num(b.get("read_bytes"))), int(_num(a.get("read_bytes")))]}
    if rr is not None:
        out["rows_ratio"] = round(rr, 4)
    if tr is not None:
        out["time_ratio"] = round(tr, 4)
    e = None
    if len(scales) >= 2 and len(rows) >= 2:
        first = scales[0]["baseline"]
        e = _growth([(rows[0], _num(first.get("read_rows"))), (rows_l, _num(b.get("read_rows")))])
        out["growth"] = {"table_rows": [rows[0], rows_l], "baseline_rows_read": [int(_num(first.get("read_rows"))), int(_num(b.get("read_rows")))],
                         "baseline_ms": [round(_num(first.get("duration_ms")), 3), round(before, 3)],
                         "saved_ms": [round(max(_num(first.get("duration_ms")) - _num(scales[0]["variant"].get("duration_ms")), 0.0), 3), round(saved, 3)],
                         **({"exponent": round(e, 3)} if e is not None else {})}
    size, basis = plausible.get(biggest, (0, "")) if biggest else (0, "")
    projected = saved
    if size and rows_l and size > rows_l and e is not None:
        # carried along the measured growth to the plausible size, never past `projection_max_factor` times the rows
        # measured: a whole-table guess (billions of rows) is not the size one statement's read grows to
        to = min(float(size), rows_l * float(settings.get("projection_max_factor", 100)))
        projected = saved * (to / rows_l) ** e
        out.update(plausible_rows=int(size), plausible_from=basis, projected_saved_ms=round(projected, 3), projected_rows=int(to))
    elif size and rows_l and size < rows_l:
        # measured larger than the table plausibly gets: the saving at that size (along the measured growth, else linear)
        projected = saved * (size / rows_l) ** (e if e is not None else 1.0)
        out.update(plausible_rows=int(size), plausible_from=basis, projected_saved_ms=round(projected, 3), projected_rows=int(size))
    elif size:
        out.update(plausible_rows=int(size), plausible_from=basis)
        if size > rows_l and e is None:
            out["projection"] = "one_size_measured"
    else:
        out["size_assumed"] = True      # nobody gave the table's size: judged at the rows the sandbox loaded (statedsizes.py)
    min_ms = float(settings.get("negligible_saved_ms", 1.0))
    kept = float(settings.get("negligible_kept_share", 0.6))
    per_day, per_basis = runs_per_day((f.get("origin") or {}).get("frequency"))
    if per_day:
        out.update(runs_per_day=per_day, runs_basis=per_basis, saved_s_per_day=round(projected * per_day / 1000, 3))
    from . import endpointworth
    rel = endpointworth.judge(f, projected, endpoints, settings)
    if rel:
        out["endpoint"] = rel
    from . import rarepath
    rare = rarepath.of(f, settings)
    if rare:
        out["path"] = rare
    why = ""
    if projected < min_ms:
        why = "small_saving"
    elif rare and projected < float(settings.get("rare_path_saved_ms", 100)):
        why = RARE
    elif rel and rel["worth"] is False:
        why = "small_share_of_endpoint"
    elif per_day and projected * per_day / 1000 < float(settings.get("negligible_scheduled_s_per_day", 10)):
        why = "rare_schedule"
    elif rr is not None and tr is not None and min(rr, tr) > kept:
        why = "constant_factor"
    out.update(negligible=bool(why), thresholds={"negligible_saved_ms": min_ms, "negligible_kept_share": kept,
                                                  "worth_endpoint_share": float(settings.get("worth_endpoint_share", 0.1)),
                                                  "worth_slowest_share": float(settings.get("worth_slowest_share", 0.1)),
                                                  "negligible_scheduled_s_per_day": float(settings.get("negligible_scheduled_s_per_day", 10)),
                                                  "rare_path_saved_ms": float(settings.get("rare_path_saved_ms", 100)),
                                                  "projection_max_factor": float(settings.get("projection_max_factor", 100))})
    if why:
        out["why"] = why
    return out


def runs_per_day(freq: dict | None) -> tuple[float | None, str]:
    """(runs a day, basis) of a statement that runs rarely: on a schedule (`trigger` scheduled, every N seconds; basis
    "schedule"), or on a request path the agent's frequency note says is rate limited ("rate limited 10/hour": at most
    that many runs a day per caller; basis "rate limit per caller"). (None, "") otherwise."""
    n = scheduled_per_day(freq)
    if n:
        return n, "schedule"
    if not isinstance(freq, dict) or freq.get("in_loop"):
        return None, ""
    m = RATE_LIMIT.search(str(freq.get("note") or ""))
    if not m or int(m.group(1)) <= 0:
        return None, ""
    return float(int(m.group(1)) * PER_DAY[m.group(2)[0].lower()]), "rate limit per caller"


def scheduled_per_day(freq: dict | None) -> float | None:
    """Runs a day of a statement that only runs on a schedule (`trigger` scheduled, every N seconds); None otherwise."""
    if not isinstance(freq, dict) or freq.get("trigger") != "scheduled" or freq.get("in_loop"):
        return None
    every = _num(freq.get("every_seconds"))
    return round(86400 / every, 3) if every > 0 else None


def words(m: dict) -> str:
    """'saves 0.30 ms per run at 9,910 rows (memberships; plausible size 10,000, profile estimate)'"""
    if not m:
        return ""
    text = f"saves {m['saved_ms']:.2f} ms per run at {m['at_rows']:,} rows ({m['before_ms']:g} -> {m['after_ms']:g} ms"
    if m.get("rows_read"):
        text += f", rows read {m['rows_read'][0]:,} -> {m['rows_read'][1]:,}"
    text += ")"
    g = m.get("growth") or {}
    if g.get("table_rows"):
        text += f"; from {g['table_rows'][0]:,} to {g['table_rows'][1]:,} rows the baseline went {g['baseline_ms'][0]:g} -> {g['baseline_ms'][1]:g} ms"
    if m.get("projected_saved_ms") is not None and m.get("projected_rows") and m["projected_rows"] < m.get("plausible_rows", 0):
        text += (f"; about {m['projected_saved_ms']:.2f} ms at {m['projected_rows']:,} rows (carried no further than "
                 f"{(m.get('thresholds') or {}).get('projection_max_factor', 100):g}x the rows measured; the {m.get('plausible_from') or 'estimated'} "
                 f"size is {m['plausible_rows']:,} rows)")
    elif m.get("projected_saved_ms") is not None:
        text += f"; about {m['projected_saved_ms']:.2f} ms at the {m.get('plausible_from') or 'estimated'} size of {m['plausible_rows']:,} rows"
    elif m.get("projection") == "one_size_measured":
        text += "; growth not measured (one size)"
    if m.get("size_assumed"):
        text += "; the table's real size was not given, so its worth assumes the size measured"
    if m.get("saved_s_per_day") is not None:
        how = "per caller at its rate limit" if m.get("runs_basis") == "rate limit per caller" else "on a schedule"
        text += f"; runs about {m['runs_per_day']:g} times a day {how}: {m['saved_s_per_day']:g} s a day"
    if m.get("endpoint"):
        from .endpointworth import words as endpoint_words
        text += "; " + endpoint_words(m["endpoint"])
    if (m.get("path") or {}).get("words"):
        text += "; " + m["path"]["words"]
    return text


# ---- how a table is written ----------------------------------------------------------------------------------------

def write_class(table: str, inventory: dict | None, facts=None, engine: str = "", plausible: tuple[int, str] | None = None,
                settings: dict | None = None) -> dict:
    """How busy `table` is with inserts: {class: busy | quiet | ordinary, sites, origins, rows, words}.

    A table's rows are what its inserts left: one the size estimate (the real catalog's rows when pulled, else the
    profile's) puts at `insert_busy_rows` or more, or that an insert site writes in a loop, or whose real catalog counts
    that many inserted rows, is busy; one at `insert_quiet_rows` or fewer, or with no insert site in the application, is
    quiet. The insert sites and where they are reached from (request handlers, jobs) are said with it."""
    cfg = settings or {}
    want = short(table)
    sites, kinds, in_loop = 0, set(), False
    for s in (inventory or {}).get("call_sites") or []:
        if s.get("is_test") or (s.get("statement") or "") not in ("insert", "upsert", "merge", "copy"):
            continue
        if want not in {short(t) for t in (s.get("writes") or s.get("tables") or [])}:
            continue
        sites += 1
        in_loop = in_loop or bool(s.get("in_loop"))
        kinds |= {str(o.get("kind") or "") for o in s.get("origins") or [] if isinstance(o, dict)}
    rows, basis = plausible or (0, "")
    inserted = None
    if facts is not None and engine:
        try:
            real = facts.tables(engine) or {}
            t = next((v for k, v in real.items() if short(k) == want), None)
        except Exception:
            t = None
        if t and t.get("inserted") is not None:
            inserted = int(t.get("inserted") or 0)
    busy, quiet = float(cfg.get("insert_busy_rows", 5_000_000)), float(cfg.get("insert_quiet_rows", 1_000_000))
    if in_loop or (rows and rows >= busy) or (inserted is not None and inserted >= busy):
        cls = "busy"
    elif inventory is not None and (sites == 0 or (rows and rows <= quiet and not in_loop)):
        cls = "quiet"
    else:
        cls = "ordinary"
    where = ", ".join(sorted(k for k in kinds if k)) or "no entry point found"
    text = (f"{sites} insert site{'s' if sites != 1 else ''} ({where})" if sites else "no insert site in the application") \
        + (", one in a loop" if in_loop else "") + (f"; about {int(rows):,} rows ({basis})" if rows else "") \
        + (f"; {inserted:,} rows inserted since the database's statistics were reset" if inserted is not None else "") \
        + {"busy": ": a busy table", "quiet": ": a quietly written table, the insert limit is loosened", "ordinary": ""}[cls]
    return {"class": cls, "sites": sites, "origins": sorted(k for k in kinds if k), "rows": int(rows or 0), "words": text}


def insert_limit(base: float, wc: dict, settings: dict) -> float:
    cls = (wc or {}).get("class")
    if cls == "busy":
        return round(base * float(settings.get("insert_cost_hot_factor", 1.0)), 3)
    if cls == "quiet":
        return round(base * float(settings.get("insert_cost_rare_factor", 2.0)), 3)
    return base


def reweigh_insert(ic: dict | None, wc: dict, settings: dict, base_limit: float, bench: dict | None = None) -> dict | None:
    """The insert side judged again with the limit for how its table is written: {within, near_limit, limit, write}.
    The one insert rule of every index, whichever path proposed it (a statement finding, the index advisor, a trigram
    index): `[bench] insert_cost_max_time_ratio` (and the storage limit) times the `[blockers]` factor of the table's
    write class, judged on the measured spread with writecost's band (writecost.within / near_limit)."""
    if not ic or not ic.get("measured"):
        return ic
    from . import writecost
    limit = insert_limit(base_limit, wc, settings)
    cfg = writecost.settings_of({**(ic.get("thresholds") or {}), **(bench or {})})
    scale = limit / base_limit if base_limit else 1.0
    cfg = {**cfg, "insert_cost_max_time_ratio": limit, "insert_cost_max_storage_ratio": float(cfg["insert_cost_max_storage_ratio"]) * scale}
    within = writecost.within(ic, cfg)
    near = writecost.near_limit(ic, cfg) if within is False else False
    return {**ic, "within": within, "near_limit": near, "weighed_limit": limit, "write": {k: wc[k] for k in ("class", "sites", "words") if k in wc}}


# ---- the finding pass ------------------------------------------------------------------------------------------------

NO_FIX_STATEMENT = ("no_variant_reads_less", "no_variant_proposed", "fix_not_asked", "fix_results_differ", "fix_changes_results", "write_state_differs")


def _run_ms(f: dict) -> float | None:
    """The statement's own measured time at the largest scale: a write's, else the baseline beside any variant."""
    ev = (f.get("outcome") or {}).get("evidence") or {}
    if isinstance(ev.get("duration_ms"), (int, float)):
        return float(ev["duration_ms"])
    got = [_num(((v.get("scales") or [{}])[-1].get("baseline") or {}).get("duration_ms")) for v in f.get("variants") or [] if v.get("scales")]
    got = [x for x in got if x > 0]
    return max(got) if got else None


def apply(findings: list[dict], *, table_rows: list[dict[str, int]], plausible: dict[str, tuple[int, str]], settings: dict,
          inventory: dict | None = None, facts=None, engine: str = "", scales: list[dict] | None = None) -> dict:
    """Change, in place, the outcome of every Fixed statement finding that is already indexed, the same fix as another
    one, or negligible; add the saving that matters (`evidence.worth`) to every one. Returns counts per reason."""
    counts = {ALREADY: 0, SAME: 0, NEGLIGIBLE: 0, RARE: 0, SLOWER: 0, DOUBTFUL: 0, "kept": 0}
    from . import indexadd      # an index that costs inserts is weighed like any fix: an index to add, never a trade-off for that
    counts["index_promoted"] = indexadd.promote(findings)
    fixed = [f for f in findings if (f.get("outcome") or {}).get("state") == "fixed" and f.get("status") == "verified"]
    kept_share = float(settings.get("negligible_kept_share", 0.6))
    # 0. an index of range columns that leaves the statement's narrowing filter (on a joined table) out: doubtful
    for f in fixed:
        key = proposed_index(win_variant(f))
        others = other_filters(f.get("baseline_sql") or "", key) if key else None
        if others:
            o = f["outcome"]
            f["outcome"] = {"state": "not_judged", "reason": DOUBTFUL, "from": "sandbox",
                            "evidence": {**(o.get("evidence") or {}), "index_columns": key["columns"], "index_table": key["table"],
                                         "other_filters": others, "verified_reads": True,
                                         "why": (f"the index on {key['table']} ({', '.join(key['columns'])}) reads every row in the range whatever "
                                                 f"{', '.join(others)} keeps; how many of them share the range in production decides the gain, "
                                                 "and generated data cannot show it")},
                            **({"sql_from": o["sql_from"]} if o.get("sql_from") else {})}
            counts[DOUBTFUL] += 1
    # 1. already indexed: an existing index serves the proposed key, or the proposed key extends an existing index that
    # already finds the rows the variant reads
    for f in fixed:
        if (f.get("outcome") or {}).get("state") != "fixed":
            continue
        key = proposed_index(win_variant(f))
        if not key:
            continue
        have = [x for x in existing_indexes(f, inventory) if x["key"]["table"] == key["table"]]
        hit = next((x for x in have if served_by(key, x["key"])), None)
        how = "serves"
        # SQLite counts only full-scan steps in read_rows. An unchanged
        # outer scan can hide a large saving on repeated inner index probes.
        ratio = (f["outcome"].get("evidence") or {}).get("bytes_ratio")
        fewer_pages = engine == "sqlite" and isinstance(ratio, (float, int)) and 0 <= ratio < kept_share
        if hit is not None and key["where"] and hit["key"]["where"] != key["where"]:
            # a partial index proposed beside a full one on the same key: the predicate is the fix when the variant reads
            # far fewer rows than the existing index made the statement read
            kept = rows_kept(f)
            if fewer_pages or kept is None or kept < kept_share:
                hit = None
        if hit is None:
            kept = rows_kept(f)
            ext = sorted((x for x in have if extends(key, x["key"])), key=lambda x: -len(x["key"]["columns"]))
            if ext and not fewer_pages and kept is not None and kept >= kept_share:
                hit, how = ext[0], "extended"
        if hit is None:
            # a write's equality key in another column order is the same index; an index the application itself creates
            # at run time (`CREATE INDEX IF NOT EXISTS` in code, not a migration) on columns of the proposed key may exist
            eq = {str(c).lower() for c in ((f.get("write") or {}).get("key") or {}).get("eq") or []}
            cols = {str(c).lower() for c in key["columns"]}
            hit = next((x for x in have if cols and cols <= eq and {str(c).lower() for c in x["key"]["columns"]} == cols), None)
            how = "same columns"
            if hit is None:
                hit = next((x for x in have if x.get("at") and not str(x["at"]).rsplit(":", 1)[0].lower().endswith(".sql")
                            and x["key"]["columns"] and {str(c).lower() for c in x["key"]["columns"]} <= cols
                            and not (fewer_pages and extends(key, x["key"]))), None)
                how = "may exist (created by the application)"
        if hit:
            o = f["outcome"]
            f["outcome"] = {"state": "nothing_to_gain", "reason": ALREADY, "from": "sandbox",
                            "evidence": {**(o.get("evidence") or {}), "existing_index": hit.get("name"), "existing_columns": hit["key"]["columns"],
                                         "existing_from": hit.get("at") or hit.get("from"), "proposed_columns": key["columns"],
                                         "existing_index_is": how, **({"rows_kept": round(rows_kept(f) or 0, 4)} if how == "extended" else {}),
                                         "verified": True}, **({"sql_from": o["sql_from"]} if o.get("sql_from") else {})}
            counts[ALREADY] += 1
    # 2. the saving that matters, for every verified win still Fixed. A variant that takes longer than the statement at the
    # largest scale (beyond `slower_time_ratio`) verified nothing: it reads fewer pages or bytes by the deciding measure and
    # is slower, so it is no gain (blocked, no_variant_reads_less, `evidence.slower`), never "Verified, negligible".
    worth: dict[int, dict] = {}
    slower = float(settings.get("slower_time_ratio", SLOWER_TIME_RATIO))
    from . import endpointworth
    ends = endpointworth.table(findings, scales, plausible, settings) if scales else None
    for f in fixed:
        m = judge_statement(f, table_rows, plausible, settings, ends)
        if m and f["outcome"].get("state") == "fixed" and m.get("before_ms") and m["after_ms"] > m["before_ms"] * slower:
            o = f["outcome"]
            f["outcome"] = {"state": "blocked", "reason": "no_variant_reads_less", "from": "sandbox",
                            "evidence": {**(o.get("evidence") or {}), "slower": {k: m.get(k) for k in ("before_ms", "after_ms", "time_ratio",
                                                                                                      "rows_read", "bytes_read", "at_rows")},
                                         "slower_time_ratio": slower},
                            "blockers": [], **({"sql_from": o["sql_from"]} if o.get("sql_from") else {})}
            f["status"] = "unverified"
            f["summary"] = (f"the variant read less by the deciding measure and ran slower: {m['before_ms']:g} -> {m['after_ms']:g} ms"
                            + (f", rows read {m['rows_read'][0]:,} -> {m['rows_read'][1]:,}" if m.get("rows_read") else ""))
            counts[SLOWER] += 1
            continue
        if m:
            f["outcome"].setdefault("evidence", {})["worth"] = {**m, "words": words(m)}
            worth[id(f)] = m
    # 2b. "Problem found, no fix yet" needs a problem that matters: a statement no fix was found for whose whole run took under
    # negligible_saved_ms with every table it reads loaded at its plausible size or more has none (no fix could save that)
    min_ms = float(settings.get("negligible_saved_ms", 1.0))
    last = table_rows[-1] if table_rows else {}
    for f in findings:
        o = f.get("outcome") or {}
        ev = o.get("evidence") or {}
        if o.get("state") != "blocked" or o.get("reason") not in NO_FIX_STATEMENT or ev.get("trade_off"):
            continue
        ms = _run_ms(f)
        tables = [short(t) for t in f.get("tables") or []]
        if ms is None or not tables or not all(plausible.get(t) for t in tables):
            continue
        # measured at the plausible size or more; or larger than a size a person gave or the real catalog read
        # (statedsizes.KNOWN), the time carried down linearly to the largest table's share of it
        from .statedsizes import known
        if not all(last.get(t, 0) >= plausible[t][0] for t in tables):
            continue
        share = max(plausible[t][0] / last[t] if known(plausible[t][1]) else 1.0 for t in tables)
        if ms * share >= min_ms:
            continue
        f["outcome"] = {"state": "nothing_to_gain", "reason": "already_cheap_measured", "from": "sandbox",
                        "evidence": {**ev, "whole_run_ms": round(ms * share, 3), "negligible_saved_ms": min_ms, "at_plausible_size": True,
                                     **({"measured_ms": round(ms, 3), "carried_to_stated_size": True} if share < 1 else {})},
                        **({"sql_from": o["sql_from"]} if o.get("sql_from") else {})}
    # 3. one index, one fix: findings whose proposed indexes serve one another (the same key, a covering twin, a prefix of a
    # longer one) are one fix. The one kept is the index that serves the others (the longest key; of equal keys the
    # largest saving); the others are call sites of it. The fix is worth doing when it is for any of its findings.
    live = [(f, proposed_index(win_variant(f))) for f in fixed if (f.get("outcome") or {}).get("state") == "fixed"]
    live = [(f, k) for f, k in live if k]

    def saving(f: dict) -> float:
        m = worth.get(id(f)) or {}
        return float(m.get("projected_saved_ms", m.get("saved_ms", 0.0)) or 0.0)
    order = sorted(live, key=lambda fk: (-len(fk[1]["columns"]), -len(fk[1]["include"]), -saving(fk[0]), str(fk[0].get("finding"))))
    keeper_of: dict[int, dict] = {}
    for i, (f, k) in enumerate(order):
        for g, kg in order[:i]:
            if id(g) in keeper_of or kg["table"] != k["table"] or not served_by(k, kg) or not set(k["include"]) <= set(kg["include"]) | set(kg["columns"]):
                continue
            keeper_of[id(f)] = g
            break
    for f, k in live:
        g = keeper_of.get(id(f))
        if g is None:
            continue
        o = f["outcome"]
        kg = proposed_index(win_variant(g)) or {}
        f["outcome"] = {"state": "nothing_to_gain", "reason": SAME, "from": "sandbox",
                        "evidence": {**(o.get("evidence") or {}), "same_fix_as": g["finding"], "served_by_columns": kg.get("columns"),
                                     "verified": True}, **({"sql_from": o["sql_from"]} if o.get("sql_from") else {})}
        m = worth.get(id(f)) or {}
        g["outcome"].setdefault("evidence", {}).setdefault("also_serves", []).append(
            {"finding": f["finding"], "file": (f.get("site") or {}).get("file"), "line": (f.get("site") or {}).get("line"),
             "proposed_columns": k["columns"], **({"saved_ms": m.get("saved_ms"), "negligible": m.get("negligible")} if m else {})})
        counts[SAME] += 1
    # 4. materiality, for what is still Fixed: negligible only when the saving is for every finding the index serves
    for f in fixed:
        o = f["outcome"]
        m = worth.get(id(f))
        if o.get("state") != "fixed" or not m:
            continue
        served = [x for x in (o.get("evidence") or {}).get("also_serves") or [] if "negligible" in x]
        if m["negligible"] and not any(x["negligible"] is False for x in served):
            reason = RARE if m.get("why") == RARE else NEGLIGIBLE
            f["outcome"] = {"state": "nothing_to_gain", "reason": reason, "from": "sandbox",
                            "evidence": {**(o.get("evidence") or {}), "verified": True}, **({"sql_from": o["sql_from"]} if o.get("sql_from") else {})}
            counts[reason] += 1
        else:
            counts["kept"] += 1
    from . import precision
    counts["precision"] = precision.apply_queries(findings, settings)       # what a kept win must also be (precision.py)
    ix = indexadd.mark(findings, settings, inventory)       # what is still Fixed and adds an index: an index to add
    counts["index_suggestions"], counts[NEGLIGIBLE] = ix["indexes"], counts[NEGLIGIBLE] + ix["time_not_saved"]
    name_costs(findings)
    return counts


def name_costs(findings: list[dict]) -> None:
    """`evidence.cost` (tradeoff.py) on every trade-off, and on a change set aside as too small that would have cost
    inserts, memory or CPU: the label names the cost, and the details of "too small to matter" still say it."""
    from . import fixgroups, tradeoff
    for f in findings:
        o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
        ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else None
        if ev is None or isinstance(ev.get("cost"), dict):
            continue
        if not (fixgroups.is_trade_off(f) or (o.get("state") == "nothing_to_gain" and o.get("reason") in (NEGLIGIBLE, RARE))):
            continue
        key = proposed_index(win_variant(f)) or {}
        w = ev.get("worth") if isinstance(ev.get("worth"), dict) else {}
        saved = {k: w[k] for k in ("saved_ms",) if isinstance(w.get(k), (int, float))}
        if isinstance(w.get("rows_ratio"), (int, float)):
            saved["rows_read_ratio"] = w["rows_ratio"]
        c = tradeoff.cost_of_outcome(o, key.get("table") or "", saved or None)
        if c:
            ev["cost"] = c
