"""Does the sandbox read what production reads? The check, the grade, and the correction.

When a real workload was pulled, each matched query is known per run: rows read, bytes read, rows returned. After the
sandbox is loaded the same baseline is measured there and the three are compared:

  close   every ratio within x1.5
  near    every ratio within x3
  off     anything further
  unchecked   nothing to compare with (no real workload for this query)

A table is graded the same way against the real catalog: uncompressed bytes per row and the compression ratio.

The correction (`corrections`) changes only what the query log can teach and the catalog can not:
  - which parameter values a query runs with: two queries that share values (the same tenant) but return very
    different numbers of rows in production can not both be right on one tenant, so the lighter reader gets parameter
    values of its own (`param_overrides` in the profile) and a fixture of its own;
  - how many rows carry the query's parameter values (a fixture's share and the column's pinned share), from rows returned;
  - how heavy those rows are compared with the table's average (a fixture's size factor on the heaviest column the
    query reads), from bytes read per row read. A table average can not carry this: the rows one tenant owns are
    often several times the average.
Rows read is not corrected directly. It follows from row width (granules), parts and the two above.

A share is only ever lowered below what the profile estimated, never raised above it. The sandbox table is smaller
than the real one, so returning as many rows as production does can need a tenant that owns half the table; a fix
that filters on the tenant then saves nothing there, and a verdict would change for a reason that is only scale.
A baseline that production reads more rows for than the sandbox tables hold is marked `scale_bound` instead.

Which production run is the target. The query log's sums give a mean per run, and a mean describes no run when most runs
are light and a few are heavy. When the pull has the spread per shape (median, 90th and 99th percentile of rows read,
bytes read and rows returned), the baseline is graded against the median run, the fit targets the median, and a second
run is built for the 99th percentile: the same query with other parameter values, on rows of their own (a fixture
`<finding>~heavy`), measured and graded on its own (`heavy`). Without the spread everything is against the mean, as
before, and the record says which it was (`graded_against`).

A target of zero. Most runs of a query often return nothing (a tenant with no activity in the bucket) and some read
nothing at all. A ratio to zero is infinite and says nothing, so a measure whose target is zero is not a ratio: it is
reported beside the ratios (`zero_targets`: production 0, what the sandbox did) and the grade is that of the other
measures. When every target is zero, the grade says whether the sandbox also read and returned nothing. The fit has a
lever for it (`empty_runs`): the typical run is given parameter values no row holds, so it reads what the key lookup
of a missing value reads (one granule per part, or nothing when the value sorts past every value of a key's first
column) and returns nothing, as production's typical run does. The variants are then also measured on the heavy run,
which returns rows, and their sameness is shown there (bench.combined_verdict).

Parts and marks selected. The pull gives, per shape, production's average SelectedParts and SelectedMarks per run. They
are two more graded measures (`selected_parts`, `selected_marks` in `ratios`, the same x1.5 / x3 bands), because rows read
can match for the wrong reason (eleven parts of a few rows each against production's one part of many) and a variant's
gain depends on how many parts and granules the baseline touched. They are graded only for the typical run and only
when the average describes it (`selected_target`: the mean rows read per run within x3 of the median's); otherwise the
average is the heavy runs' and it is reported beside the run (`selected.graded` false, `selected.not_graded` why). A
target of zero is a zero target as for the reads. The heavy run is never graded on them: its target is a percentile and
production gives no percentile of parts. The fit has a lever for parts (`part_corrections`, parts.py): the shape of a
table's time-ranged parts.
"""

from __future__ import annotations

import copy
import hashlib
import re

from . import sizes

CLOSE, NEAR = 1.5, 3.0
SCALE_BOUND = 0.5            # production rows read per run over the sandbox table's rows, from which the scale explains the gap
SPREAD_WARNING = 10.0        # production's heaviest run over its mean run, from which the mean stops describing a run
GRADES = ("close", "near", "off", "unchecked")
METRICS = (("rows_read", "read_rows", "rows_read_per_run"), ("bytes_read", "read_bytes", "bytes_read_per_run"),
           ("rows_returned", "result_rows", "rows_returned_per_run"))
MIN_SHARE, MAX_SHARE = 1e-7, 0.5
MIN_FACTOR, MAX_FACTOR = 0.1, 10.0
SIZE_NEEDS_ROWS_WITHIN = 2.0
SPLIT_AT = 3.0               # two candidates on one fixture whose wanted row counts differ by more than this get separate values
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def ratio(sandbox, production) -> float | None:
    """sandbox / production. Small counts are compared with one added to each: 1 row against 2 is not "twice"."""
    if production is None or sandbox is None:
        return None
    s, p = float(sandbox), float(production)
    if p < 20 and s < 20:
        s, p = s + 1, p + 1
    if p <= 0 or s <= 0:
        return None if p <= 0 and s <= 0 else (0.0 if s <= 0 else float("inf"))
    return round(s / p, 4)


def spread(r: float | None) -> float:
    """How far a ratio is from 1, as a factor >= 1."""
    if r is None:
        return 1.0
    if r <= 0 or r == float("inf"):
        return float("inf")
    return max(r, 1 / r)


def grade(ratios: list[float | None]) -> str:
    known = [r for r in ratios if r is not None]
    if not known:
        return "unchecked"
    worst = max(spread(r) for r in known)
    return "close" if worst <= CLOSE else "near" if worst <= NEAR else "off"


def grade_with_zeros(ratios: dict[str, float | None], zero: dict[str, dict]) -> str:
    """The grade of the measures with a target above zero. When every target is zero (production's typical run reads
    and returns nothing), whether the sandbox did nothing too: close when it did, off when it read or returned anything."""
    if any(r is not None for r in ratios.values()) or not zero:
        return grade(list(ratios.values()))
    return "close" if all(not (z.get("sandbox") or 0) for z in zero.values()) else "off"


HEAVY = "~heavy"             # the finding id of a query's heavy run: "Q-001~heavy"
QUANTILES = ("median", "p90", "p99")


def quantiles(production: dict | None, at: int) -> dict | None:
    """One quantile of production's runs as a per-run target ({rows_read_per_run, ...}), or None without the spread.
    `at`: 0 the median, 1 the 90th percentile, 2 the 99th."""
    sp = (production or {}).get("spread")
    if not isinstance(sp, dict) or not all(isinstance(sp.get(name), list) and len(sp[name]) == 3 for name, _, _ in METRICS):
        return None
    return {theirs: sp[name][at] for name, _, theirs in METRICS}


def target(production: dict) -> dict:
    """What one sandbox run is compared with: production's median run when the pull has the spread, else its mean run.
    {rows_read_per_run, bytes_read_per_run, rows_returned_per_run, basis}. An entry that already is a quantile (a heavy
    run's) says so in `basis` and is taken as it is."""
    median = quantiles(production, 0)
    if median:
        return {**median, "basis": "median"}
    return {**{theirs: production.get(theirs) for _, _, theirs in METRICS}, "basis": production.get("basis") or "mean"}


SELECTED = (("selected_parts", "selected_parts", "selected_parts_per_run"), ("selected_marks", "selected_marks", "selected_marks_per_run"))


def selected_target(production: dict) -> tuple[dict | None, str]:
    """Production's average parts and marks selected per run as the typical run's target, or (None, why not).

    The pull gives an average over all runs, not a median. It stands for the typical run when the runs read alike:
    the mean rows read per run within x SPLIT_AT of the median run's. When a few heavy runs pull the mean far above the
    median (a query whose typical run reads 16 rows and whose 99th percentile reads millions), the average marks are
    the heavy runs' and grading the typical run against them would chase the wrong run: then reported, not graded."""
    if production.get("selected_parts_per_run") is None:
        return None, "the pull has no parts selected per run for this query"
    median = quantiles(production, 0)
    if median:
        apart = spread(ratio(production.get("rows_read_per_run"), median.get("rows_read_per_run")))
        if apart > SPLIT_AT:
            return None, (f"production's mean run reads {'far more than' if apart == float('inf') else f'x{apart:.0f}'} the rows of its median run: "
                          "the average parts and marks per run are the heavy runs', not the typical run's")
    return {"selected_parts_per_run": production.get("selected_parts_per_run"),
            "selected_marks_per_run": production.get("selected_marks_per_run")}, ""


def check(measurement: dict, production: dict | None, table_rows: int = 0) -> dict:
    """The fidelity record of one baseline: production per run, the sandbox/production ratios and the grade.
    `table_rows`: rows in the largest sandbox table the query reads, to say when the scale alone explains a gap.

    Graded against production's median run when the spread is known (`graded_against`: median), else against the mean.
    `production` is always the mean per run; `production_typical` the median the grade used; `ratios_to_mean` the same
    comparison against the mean, for reading beside pulls that had no spread."""
    if not production or not measurement or not measurement.get("ok"):
        return {"grade": "unchecked", "ratios": {}, "production": None}
    aim = target(production)
    ratios, zero = {}, {}
    for name, ours, theirs in METRICS:
        want = aim.get(theirs)
        if want is not None and float(want) <= 0:
            # a ratio to zero is infinite: reported as what the sandbox did, not graded (see the module's docstring)
            ratios[name] = None
            zero[name] = {"production": 0, "sandbox": measurement.get(ours)}
        else:
            ratios[name] = ratio(measurement.get(ours), want)
    out = {"grade": grade_with_zeros(ratios, zero), "ratios": ratios, "graded_against": aim["basis"],
           "production": {theirs: production.get(theirs) for _, _, theirs in METRICS}}
    if zero:
        out["zero_targets"] = zero
    if aim["basis"] == "median":
        out["production_typical"] = {theirs: aim[theirs] for _, _, theirs in METRICS}
        out["production_heavy"] = quantiles(production, 2)
        out["ratios_to_mean"] = {name: ratio(measurement.get(ours), production.get(theirs)) for name, ours, theirs in METRICS}
        sp = production["spread"]
        out["spread"] = {**{name: list(sp[name]) for name, _, _ in METRICS}, "method": sp.get("method", ""),
                         **({"of_executions": sp["of_executions"]} if sp.get("of_executions") is not None else {})}
    for key in ("no_result_share", "no_read_share"):
        if production.get(key) is not None:
            out[key] = production[key]
    if production.get("selected_parts_per_run") is not None and measurement.get("selected_parts") is not None:
        # parts and marks the run selected against production's average per run: graded beside the three reads when that
        # average describes the typical run (selected_target), else reported only
        mine = {"parts": measurement.get("selected_parts"), "marks": measurement.get("selected_marks")}
        theirs_ = {"parts": production.get("selected_parts_per_run"), "marks": production.get("selected_marks_per_run")}
        aim_sel, why = selected_target(production)
        out["selected"] = {"sandbox": mine, "production": theirs_, "ratios": {k: ratio(mine[k], theirs_[k]) for k in ("parts", "marks")},
                           "graded": aim_sel is not None, **({"not_graded": why} if why else {})}
        if aim_sel is not None:
            for name, ours, theirs in SELECTED:
                want = aim_sel.get(theirs)
                if want is None or measurement.get(ours) is None:
                    continue
                if float(want) <= 0:
                    ratios[name] = None
                    zero[name] = {"production": 0, "sandbox": measurement.get(ours)}
                else:
                    ratios[name] = ratio(measurement.get(ours), want)
            out["grade"] = grade_with_zeros(ratios, zero)
            if zero:
                out["zero_targets"] = zero
    if table_rows and (aim.get("rows_read_per_run") or 0) > table_rows * SCALE_BOUND:
        # production reads about as many rows per run as the sandbox's largest table holds: rows read can not match here
        out["scale_bound"] = True
    top, mean = production.get("max_bytes_read_per_run"), production.get("bytes_read_per_run")
    if top and mean:
        # The log gives a mean per run. When one run read many times the mean, the mean mixes light and heavy runs
        # (a query that often finds nothing and sometimes scans a table), and one sandbox run can match only one kind.
        out["production_spread"] = round(top / mean, 1)
        out["mean_hides_spread"] = top / mean >= SPREAD_WARNING
    return out


def check_table(stats: dict, real: dict | None) -> dict:
    """A loaded table against the real one: uncompressed bytes per row and compression ratio."""
    if not real or not stats.get("rows") or (real.get("rows") or 0) < 1000 or not real.get("uncompressed_bytes"):
        return {"grade": "unchecked", "ratios": {}}
    ours_row = stats.get("uncompressed", 0) / stats["rows"]
    real_row = real["uncompressed_bytes"] / real["rows"]
    ratios = {"row_bytes": ratio(ours_row, real_row)}
    if real.get("bytes_on_disk") and stats.get("bytes_on_disk"):
        ratios["compression"] = ratio(stats.get("uncompressed", 0) / stats["bytes_on_disk"], real["uncompressed_bytes"] / real["bytes_on_disk"])
    return {"grade": grade(list(ratios.values())), "ratios": ratios,
            "row_bytes": round(ours_row, 1), "real_row_bytes": round(real_row, 1)}


def _fixture_ids(fixture_id: str) -> list[str]:
    return [p.strip() for p in str(fixture_id or "").split("+") if p.strip()]


def heaviest_column(cand: dict, profile: dict) -> tuple[str, str] | None:
    """(table, column): the largest text column of the candidate's tables that its baseline reads."""
    sql = cand.get("baseline_sql") or ""
    star = bool(re.search(r"(?:\bSELECT\s+|\.)\*", sql, re.I))
    best, best_size = None, 0.0
    for t in profile.get("tables") or []:
        if t["name"] not in cand.get("tables", []) and t["name"].split(".")[-1] not in cand.get("tables", []):
            continue
        for c in t.get("columns") or []:
            if c.get("kind") != "text" or not (star or re.search(rf"\b{re.escape(c['name'])}\b", sql)):
                continue
            size = sizes.mean_bytes(c) or float(c.get("avg_len") or 40)
            if size > best_size:
                best, best_size = (t["name"], c["name"]), size
    return best


def alternate(value, tag: str) -> str | None:
    """Another value of the same shape (a different tenant id), or None when the value is not an identifier."""
    v = str(value)
    if not v or re.fullmatch(r"-?\d+(\.\d+)?", v) or v.lower() in ("true", "false", "null"):
        return None
    digest = hashlib.sha1(f"{v}/{tag}".encode()).hexdigest()
    if UUID.match(v):
        return v[:24] + digest[:12]
    if re.fullmatch(r"[0-9a-f]{16,}", v):
        return (digest * 4)[:len(v)]
    return f"{v}-{tag.lower()}"


def second_values(cand: dict, profile: dict, fixtures: list[dict], tag: str) -> tuple[dict, dict]:
    """(mapping, overrides) for a run that gets rows of its own: every value the fixtures set -> its second value, and
    parameter -> its second value.

    The parameters a fixture carries get a second value. So do the other values the fixtures set that the query does
    not name itself: an identifier that only ties the run's rows together (a row key, a session id). Left
    as it was, the second run's rows hold the same key as the first's, and on a deduplicating table keyed on it
    (ReplacingMergeTree ORDER BY row_key) FINAL keeps one row of the two: one run's rows are lost. The
    same value gets the same second value in every table, so the joins between them still hold. A value the query
    names (status = 'active') is kept."""
    carried = {str(v.get("value")) for f in fixtures for v in f.get("values") or []}
    mapping, overrides = {}, {}
    for name, value in params_of(cand, profile).items():
        new = alternate(value, tag) if str(value) in carried else None
        if new:
            mapping[str(value)], overrides[name] = new, new
    if overrides:
        sql = cand.get("baseline_sql") or ""
        for value in sorted(carried - set(mapping)):
            new = alternate(value, tag) if value and value not in sql else None
            if new:
                mapping[value] = new
    return mapping, overrides


def params_of(cand: dict, profile: dict) -> dict:
    """The parameters a candidate is run with: its own, with the profile's overrides on top."""
    return {**(cand.get("params") or {}), **((profile.get("param_overrides") or {}).get(cand["finding"]) or {})}


def _wanted_rows(m: dict, p: dict) -> float | None:
    returned = ratio(m.get("result_rows"), target(p).get("rows_returned_per_run"))
    return None if returned in (None, 0.0, float("inf")) else 1 / returned


def heavy_runs(candidates: list[dict], production: dict[str, dict], profile: dict) -> tuple[dict, dict]:
    """Give every query whose 99th-percentile run is far from its median run a second, heavy run.

    Returns a copy of the profile with a fixture `<finding>~heavy` beside each such query's own fixture (the same
    columns, other values of the same shape, a larger share of the rows) and `param_overrides` for it, and
    {candidates, production, notes}: the heavy runs as candidates of their own (finding `<finding>~heavy`) with the 99th
    percentile as their production target, so the fit corrects them like any other; `notes` says, per query with a
    spread, whether a heavy run was built and why not.

    The first share is the typical fixture's times how many more rows the heavy run returns; the fit only lowers it."""
    out = copy.deepcopy(profile)
    extra: dict = {"candidates": [], "production": {}, "notes": []}
    for cand in candidates:
        p = production.get(cand["finding"])
        typical, heavy = quantiles(p, 0), quantiles(p, 2)
        if not typical or not heavy:
            continue
        apart = max(spread(ratio(heavy[theirs], typical[theirs])) for _, _, theirs in METRICS)
        if apart <= SPLIT_AT:
            extra["notes"].append({"finding": cand["finding"], "built": False, "reason": "the 99th-percentile run is within "
                                   f"x{SPLIT_AT:g} of the median run: one run stands for both"})
            continue
        fixtures = [(t, f) for t in out.get("tables") or [] for f in list(t.get("fixtures") or []) if cand["finding"] in _fixture_ids(f.get("id"))]
        mapping, overrides = second_values(cand, out, [f for _, f in fixtures], f"{cand['finding']}-heavy")
        if not overrides:
            extra["notes"].append({"finding": cand["finding"], "built": False, "reason": "no fixture carries a parameter value that "
                                   "could be given a second value (the parameters are numbers, or the profile pins none of them)"})
            continue
        more = ratio(heavy["rows_returned_per_run"], typical["rows_returned_per_run"])
        more = min(max(more, 1.0), 1000.0) if more not in (None, float("inf")) else 1000.0
        for t, f in fixtures:
            own = copy.deepcopy(f)
            own["id"] = cand["finding"] + HEAVY
            for key in ("size_factors", "share_estimated"):
                own.pop(key, None)
            for v in own.get("values") or []:
                v["value"] = mapping.get(str(v.get("value")), v.get("value"))
            own["share"] = min(max(float(f.get("share") or 0) * more, MIN_SHARE), MAX_SHARE)
            own["min_rows"] = max(int(round(int(f.get("min_rows") or 1) * more)), 1)
            if own.get("target_rows") is not None:
                # a statement production ran: its heavy run's rows are production's 99th percentile (bench.target_shares)
                own["target_rows"] = int(heavy.get("rows_read_per_run") or 0)
            t["fixtures"].append(own)
        out.setdefault("param_overrides", {})[cand["finding"] + HEAVY] = overrides
        extra["candidates"].append({**cand, "finding": cand["finding"] + HEAVY, "heavy_of": cand["finding"]})
        # ranked just behind its own typical run, so a fixture the two share with a third query follows the typical one
        extra["production"][cand["finding"] + HEAVY] = {**heavy, "basis": "p99", "executions": p.get("executions"),
                                                        "read_bytes": (p.get("read_bytes") or 0) * 0.99, "aggregate": p.get("aggregate")}
        extra["notes"].append({"finding": cand["finding"], "built": True, "apart": round(apart, 1) if apart != float("inf") else None})
    return out, extra


PAST_EVERY_STRING = "\U0010ffff"     # sorts after every UTF-8 string: a String key value no generated row holds or passes


def successor(value) -> str | None:
    """A value of the same shape that sorts right after `value` and that no generated row holds: the last hex digit of
    an identifier counted up (a uuid stays a uuid), else the value with a suffix. None for a number or a boolean."""
    v = str(value)
    if not v or re.fullmatch(r"-?\d+(\.\d+)?", v) or v.lower() in ("true", "false", "null"):
        return None
    if UUID.match(v) or re.fullmatch(r"[0-9a-f]{16,}", v, re.I):
        chars = list(v)
        for i in range(len(chars) - 1, -1, -1):
            if chars[i] == "-":
                continue
            digit = int(chars[i], 16)
            if digit < 15:
                chars[i] = format(digit + 1, "x")
                return "".join(chars)
            chars[i] = "0"
        return None
    return f"{v}-none"


def empty_runs(candidates: list[dict], production: dict[str, dict], profile: dict,
               string_columns: dict[str, set[str]] | None = None, sort_keys: dict[str, list[str]] | None = None) -> tuple[dict, list[dict]]:
    """Make the typical run of every query whose typical production run returns nothing a run that returns nothing.

    The fixture of a query puts rows under its parameter values, so its run returns rows; production's median run of
    these queries returns none (a tenant with nothing in the bucket), and a ratio to that is infinite and no fit can
    close it. The typical run is given parameter values no row holds instead (`param_overrides`), so what it reads is
    what the key lookup of a missing value reads, and that is graded on rows and bytes read:
      - production's median run reads rows: the value sorts right after the fixture's (`successor`), among the values
        the table holds, so the lookup reads the granules where it would be;
      - production's median run reads nothing: the value sorts past every value of the column (String columns only,
        `string_columns`: table -> its String columns; else the successor), so a key that leads with the column
        excludes every granule. Production may read nothing for another reason (a bucket no part covers); the sandbox
        reproduces what is read, not why.
    Only parameters a fixture carries are changed: a time window stays. Run after `heavy_runs`, whose heavy run takes
    the fixture values. Returns a copy of the profile and one note per query: {finding, empty, reads, params}."""
    out = copy.deepcopy(profile)
    notes = []
    for cand in candidates:
        typical = quantiles(production.get(cand["finding"]), 0)
        nothing, why = matched_nothing(production.get(cand["finding"]))
        if not typical or not nothing:
            continue
        reads_nothing = (typical.get("rows_read_per_run") or 0) <= 0
        where: dict[str, list[tuple[str, str]]] = {}
        for t in out.get("tables") or []:
            for f in t.get("fixtures") or []:
                if cand["finding"] in _fixture_ids(f.get("id")):
                    for v in f.get("values") or []:
                        where.setdefault(str(v.get("value")), []).append((t["name"], v.get("column")))
        overrides = {}
        params = params_of(cand, out)
        deepest = None
        if not reads_nothing and sort_keys:
            # a run that reads the granule where its value would be: only the value of the deepest key column the fixture
            # sets is missing (tenant found, user not), so the key lookup ends among the tenant's rows, as a run
            # for a tenant's unknown user does; changing every value would land it anywhere, or past every part
            depth = {name: max((sort_keys.get(table, []).index(col) for table, col in where.get(str(value)) or []
                                if col in sort_keys.get(table, [])), default=-1) for name, value in params.items()}
            if depth and max(depth.values()) >= 0:
                deepest = max(depth, key=lambda n: depth[n])
        for name, value in params.items():
            places = where.get(str(value))
            if not places or (deepest is not None and name != deepest):
                continue
            strings = string_columns is not None and all(col in (string_columns.get(table) or set()) for table, col in places)
            new = PAST_EVERY_STRING + str(value) if reads_nothing and strings else successor(value)
            if new:
                overrides[name] = new
        if not overrides:
            notes.append({"finding": cand["finding"], "empty": False,
                          "reason": "no fixture carries a parameter value that could be replaced by one no row holds"})
            continue
        out.setdefault("param_overrides", {})[cand["finding"]] = {**((out.get("param_overrides") or {}).get(cand["finding"]) or {}), **overrides}
        notes.append({"finding": cand["finding"], "empty": True, "reads": "nothing" if reads_nothing else "rows",
                      "params": sorted(overrides), **({"because": why} if why else {})})
    return out, notes


KEY_ONLY_BYTES = 8.0         # bytes per row read up to which a run read no more than one key column
KEY_ONLY_APART = 10.0        # ... when the 90th-percentile run reads this many times more bytes per row


def matched_nothing(production: dict | None) -> tuple[bool, str]:
    """Whether production's typical (median) run of a query found no row: (yes, why when it is not plain).

    Plainly, when it returns nothing. An aggregate without groups (`SELECT count() ... WHERE tenant = ?`) returns its one
    row anyway; that its median run found nothing shows in what it read: about one key column per row (KEY_ONLY_BYTES)
    where the runs that find rows read many times more per row (the 90th percentile, KEY_ONLY_APART). It looked a value
    up in the primary key, read the key's granule and stopped. Such a run is made a run that finds nothing as well."""
    typical, wide = quantiles(production, 0), quantiles(production, 1)
    if not typical:
        return False, ""
    if (typical.get("rows_returned_per_run") or 0) <= 0:
        return True, ""
    returned = ((production or {}).get("spread") or {}).get("rows_returned") or []
    one_row = bool(returned) and all((r or 0) <= 1 for r in returned)       # every run returns one row: its result says nothing
    if (typical.get("rows_returned_per_run") or 0) > 1 or not ((production or {}).get("aggregate") or one_row) or not wide:
        return False, ""
    rows, size = float(typical.get("rows_read_per_run") or 0), float(typical.get("bytes_read_per_run") or 0)
    rows90, size90 = float(wide.get("rows_read_per_run") or 0), float(wide.get("bytes_read_per_run") or 0)
    if rows <= 0 or rows90 <= 0:
        return False, ""
    per, per90 = size / rows, size90 / rows90
    if per <= KEY_ONLY_BYTES and per * KEY_ONLY_APART <= per90:
        return True, (f"production's median run returned its one row of an aggregate and read {per:.1f} bytes per row, against "
                      f"{per90:,.0f} at the 90th percentile: it read the key and found no row")
    return False, ""


def split_shared(ranked: list[dict], measurements: dict, production: dict, profile: dict) -> list[dict]:
    """Give a candidate its own parameter values when it shares a fixture with a heavier reader that needs a very
    different number of rows. Changes `profile` in place; returns the changes."""
    changes: list[dict] = []
    for lead_at, lead in enumerate(ranked):
        for other in ranked[lead_at + 1:]:
            shared = [(t, f) for t in profile.get("tables") or [] for f in t.get("fixtures") or []
                      if {lead["finding"], other["finding"]} <= set(_fixture_ids(f.get("id")))]
            a = _wanted_rows(measurements[lead["finding"]], production[lead["finding"]])
            b = _wanted_rows(measurements[other["finding"]], production[other["finding"]])
            if not shared or not a or not b or spread(a / b) <= SPLIT_AT:
                continue
            mapping, overrides = second_values(other, profile, [f for _, f in shared], other["finding"])
            if not overrides:
                continue
            for t, f in shared:
                own = copy.deepcopy(f)
                own["id"] = other["finding"]
                own.pop("size_factors", None)
                for v in own.get("values") or []:
                    v["value"] = mapping.get(str(v.get("value")), v.get("value"))
                f["id"] = "+".join(x for x in _fixture_ids(f.get("id")) if x != other["finding"])
                t["fixtures"].append(own)
                changes.append({"finding": other["finding"], "table": t["name"], "fixture": own["id"], "what": "own parameter values",
                                "from": 0.0, "to": float(own.get("share") or 0),
                                "because": f"shares its values with {lead['finding']}, which needs {spread(a / b):.0f}x "
                                           f"{'fewer' if a < b else 'more'} rows"})
            profile.setdefault("param_overrides", {})[other["finding"]] = overrides
    return changes


def corrections(candidates: list[dict], measurements: dict[str, dict], production: dict[str, dict], profile: dict,
                lever: str = "all") -> tuple[dict, list[dict]]:
    """A corrected copy of the profile and the list of changes, from one round of baseline measurements.

    `lever`: "fixtures" (shares, sizes, own parameter values), "parts" (the shape of time-ranged parts,
    part_corrections) or "all". The fit pulls one per round (bench.fit_to_production).

    A fixture shared by several candidates ("Q-001+Q-004") follows the one that reads the most in production; a
    candidate that needs a very different number of rows is first given values of its own (`split_shared`)."""
    out = copy.deepcopy(profile)
    ranked = sorted((c for c in candidates if c["finding"] in production and (measurements.get(c["finding"]) or {}).get("ok")),
                    key=lambda c: -(production[c["finding"]].get("read_bytes") or production[c["finding"]].get("bytes_read_per_run") or 0))
    if lever == "parts":
        return out, part_corrections(ranked, measurements, production, out)
    changes: list[dict] = split_shared(ranked, measurements, production, out)
    done: set[tuple[str, str]] = set()
    for cand in ranked:
        m, p = measurements[cand["finding"]], target(production[cand["finding"]])     # the median run when the spread is known
        returned = ratio(m.get("result_rows"), p.get("rows_returned_per_run"))
        want_rows = None if returned in (None, 0.0, float("inf")) or spread(returned) <= 1.2 else 1 / returned
        per_row = per_row_prod = None
        if m.get("read_rows") and p.get("rows_read_per_run"):
            per_row, per_row_prod = m["read_bytes"] / m["read_rows"], p["bytes_read_per_run"] / p["rows_read_per_run"]
        want_size = per_row_prod / per_row if per_row and per_row_prod and spread(per_row_prod / per_row) > 1.2 else None
        # Bytes per row read says how heavy the rows are only when about as many rows are read as in production. When
        # the sandbox reads far fewer or more (its tables are smaller, the key prunes differently), the quotient is
        # about the row count, and "correcting" sizes with it would shrink or inflate payloads for no reason.
        if spread(ratio(m.get("read_rows"), p.get("rows_read_per_run"))) > SIZE_NEEDS_ROWS_WITHIN:
            want_size = None
        heavy = heaviest_column(cand, out) if want_size else None
        for t in out.get("tables") or []:
            if t["name"] not in cand.get("tables", []):
                continue
            for f in t.get("fixtures") or []:
                if cand["finding"] not in _fixture_ids(f.get("id")) or (t["name"], str(f.get("id"))) in done:
                    continue
                done.add((t["name"], str(f.get("id"))))
                # Small dimension tables are left alone: the fixture there is one configuration row, not a volume.
                if want_rows and int(t.get("rows") or 0) >= 10_000:
                    before = float(f.get("share") or 0)
                    estimated = float(f.setdefault("share_estimated", before))       # what the profile said, kept as the ceiling
                    f["share"] = min(max(before * want_rows, MIN_SHARE), MAX_SHARE, estimated)
                    applied = f["share"] / before if before else 1.0
                    f["min_rows"] = max(int(round(int(f.get("min_rows") or 1) * applied)), 1)
                    # the same value pinned on the column puts it on rows outside the fixture too: those follow
                    values = {v.get("column"): str(v.get("value")) for v in f.get("values") or []}
                    for c in t.get("columns") or []:
                        for pin in c.get("pinned") or []:
                            if values.get(c["name"]) == str(pin.get("value")):
                                pin["share"] = min(max(float(pin.get("share") or 0) * applied, 0.0), MAX_SHARE)
                    if applied != 1.0:
                        changes.append({"finding": cand["finding"], "table": t["name"], "fixture": f.get("id"), "what": "share",
                                        "from": before, "to": f["share"], "because": f"rows returned x{returned:g} of production"})
                if heavy and heavy[0] == t["name"]:
                    factors = f.setdefault("size_factors", [])
                    entry = next((s for s in factors if s.get("column") == heavy[1]), None)
                    if entry is None:
                        entry = {"column": heavy[1], "factor": 1.0}
                        factors.append(entry)
                    before = float(entry["factor"])
                    entry["factor"] = round(min(max(before * want_size, MIN_FACTOR), MAX_FACTOR), 4)
                    changes.append({"finding": cand["finding"], "table": t["name"], "fixture": f.get("id"), "what": f"size of {heavy[1]}",
                                    "from": before, "to": entry["factor"],
                                    "because": f"{per_row:,.0f} bytes per row read against {per_row_prod:,.0f} in production"})
    if lever == "all":
        changes += part_corrections(ranked, measurements, production, out)
    return out, changes


def part_corrections(ranked: list[dict], measurements: dict, production: dict, profile: dict) -> list[dict]:
    """The part-layout lever: change the shape of a table's time-ranged parts (`part_shape.ratio`, parts.py) when the
    typical run selects a very different number of parts than production's runs do. Changes `profile` in place.

    Only a table whose parts are cut by time has the lever (bench sets `part_shape` on it). Too many parts selected:
    the parts become more even (a recent window meets fewer small parts at the head); too few: more skewed. Which way
    helps depends on where the query's window falls, so this is a step the fit takes and measures, and undoes when the
    grades get worse. A table read by several queries follows the one that reads the most in production, as fixtures do."""
    from . import parts
    changes, done = [], set()
    by_name = {t["name"]: t for t in profile.get("tables") or []}
    for cand in ranked:
        m = measurements.get(cand["finding"]) or {}
        fid = check(m, production[cand["finding"]])
        r = (fid.get("ratios") or {}).get("selected_parts")
        shaped = [by_name[n] for n in cand.get("tables") or [] if n in by_name and (by_name[n].get("part_shape") or {}).get("ratio") is not None]
        if r is None or not shaped:
            continue
        t = max(shaped, key=lambda x: int(x.get("rows") or 0))
        if t["name"] in done:
            continue
        done.add(t["name"])          # the heaviest reader decides, also when it is already close: a lighter one does not move it
        if spread(r) <= CLOSE:
            continue
        before = parts.clamp_ratio(t["part_shape"]["ratio"])
        after = parts.step(before, r > 1)
        if after == before:
            continue
        t["part_shape"] = {**t["part_shape"], "ratio": round(after, 4), "basis": "fitted"}
        changes.append({"finding": cand["finding"], "table": t["name"], "fixture": None, "what": "part size ratio", "from": before,
                        "to": t["part_shape"]["ratio"], "because": f"parts selected x{r:g} of production"})
    return changes


# ---- CPU and memory against production -----------------------------------------------------------
# Graded beside the read grade, never into it: `fidelity.grade` stays the grade of rows, bytes and rows returned (and
# parts and marks), and `fidelity.resources` {cpu, memory} says whether the sandbox's CPU and memory behave like
# production's. A measure whose production figure is missing is "unchecked" and lowers nothing.
#
#   memory   the sandbox baseline's peak (the memory tracker's, ClickHouse only) / production's typical (p50) peak, the same
#            bands (x1.5 close, x3 near); the heavy run against production's p99
#   cpu      milliseconds differ by machine, so CPU is graded relative to the run: factor = sandbox CPU per run / production's
#            typical CPU per run; the machine factor is the median factor of the run's candidates whose reads are graded
#            close; a candidate's `cpu_per_byte` = its factor / the machine factor. Fewer than
#            `[bench] machine_factor_min_candidates` close candidates: CPU is not graded (`machine_factor.used` false).


def sandbox_memory(m: dict | None) -> float | None:
    """The sandbox run's typical peak memory: the median of the timed runs when they were kept, else the measurement's."""
    if not m or not m.get("ok") or m.get("memory_kind") != "tracker":
        return None
    runs = sorted(x for x in ((m.get("runs_detail") or {}).get("memory_bytes") or []) if x is not None)
    if runs:
        return float(runs[len(runs) // 2])
    return float(m["memory_bytes"]) if m.get("memory_bytes") else None


def cpu_factor(m: dict | None, production: dict | None) -> float | None:
    """sandbox CPU per run / production's typical CPU per run (both user + system, getrusage), or None."""
    want = ((production or {}).get("cpu_ms_per_run") or {}).get("q50")
    have = (m or {}).get("cpu_ms") if (m or {}).get("cpu_kind") == "rusage" else None
    if not want or have is None or float(want) <= 0 or float(have) <= 0:
        return None
    return round(float(have) / float(want), 4)


def machine_factor(candidates: list[tuple[str, float | None]], min_candidates: int) -> dict:
    """{median, low, high, candidates, min_candidates, used} over (read grade, cpu factor) of the run's candidates: only
    close-graded ones with a factor count. `used` false below `min_candidates`: CPU is then not graded at all."""
    factors = sorted(f for g, f in candidates if g == "close" and f)
    out: dict = {"candidates": len(factors), "min_candidates": int(min_candidates), "used": len(factors) >= max(int(min_candidates), 1)}
    if factors:
        mid = len(factors) // 2
        out["median"] = round(factors[mid] if len(factors) % 2 else (factors[mid - 1] + factors[mid]) / 2, 4)
        out["low"], out["high"] = round(factors[0], 4), round(factors[-1], 4)
    return out


def resource_check(record: dict | None, production: dict | None, machine: dict | None) -> dict:
    """{ratios: {memory, memory_heavy, cpu_per_byte}, resources: {cpu, memory}, cpu_factor} for one benchmarked baseline."""
    base = (record or {}).get("baseline") or {}
    out: dict = {"ratios": {}, "resources": {"cpu": "unchecked", "memory": "unchecked"}}
    mem = (production or {}).get("memory_per_run") or {}
    have = sandbox_memory(base)
    if have and mem.get("q50"):
        r = ratio(have, mem["q50"])
        out["ratios"]["memory"] = r
        grades = [r]
        heavy = ((record or {}).get("fidelity") or {}).get("heavy") or {}
        hm = (heavy.get("measured") or {}).get("memory_bytes")
        if heavy.get("built") and hm and mem.get("q99"):
            out["ratios"]["memory_heavy"] = ratio(hm, mem["q99"])
            grades.append(out["ratios"]["memory_heavy"])
        out["resources"]["memory"] = grade(grades)
    f = cpu_factor(base, production)
    if f is not None:
        out["cpu_factor"] = f
        if machine and machine.get("used") and machine.get("median"):
            out["ratios"]["cpu_per_byte"] = round(f / machine["median"], 4)
            out["resources"]["cpu"] = grade([out["ratios"]["cpu_per_byte"]])
    return out
