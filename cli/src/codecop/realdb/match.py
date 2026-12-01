"""Matching the real workload to the repo's call sites. Runs locally: no database, no agent.

Both sides are reduced to a *shape*: the statement with every literal and every driver parameter
turned into `?`, lists collapsed, case, quoting, whitespace and database prefixes removed. The server
already did the first step for its side (`normalizeQuery`, pg_stat_statements); the repo side has
`{name:Type}`, `%(name)s`, `$1`, `?` and run-time fragments marked «...».

Three grades, reported separately because they are not equally sure:

  exact     the two shapes are identical. Also exact, with `how` saying which: `reformatted`, when they differ
            only in what the server changes when it logs a statement it parsed (parentheses around every
            condition, AS before an alias, _CAST around a typed parameter, toDateTime around a bound time);
            `identifier`, when the server masked a long quoted identifier as `?` and everything else is equal
  template  the call site has run-time fragments («...» from discover, `{{...}}` in a .sql template); its
            shape, with each fragment as a wildcard, matches the whole real statement, and the fixed text is
            most of it
  part      the call site's whole SQL is one piece of a longer real statement (a .sql fragment that code
            joins with others at run time): the place is known, the share of the cost is not
  likely    same tables and nearly the same tokens (Jaccard >= 0.85): a guess, never used as proof

`exact` and `template` are sure and are what ranking and coverage use. `part` and `likely` are reported.

A real statement can match several call sites (the same SQL is sent from several places) and a call
site several real statements (one template, many run-time variants).
"""

from __future__ import annotations

from datetime import datetime

import re
from collections import defaultdict

from .ratios import classify, ratios

FRAGMENT = "«»"       # «» stands for one run-time fragment in a shape
IDENT = "¤"            # stands for an identifier the server masked (normalizeQuery turns a long quoted name into `?`)
TEMP_TABLE = re.compile(r"_tmp_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
MIN_PART = 200        # characters a call site's SQL needs before finding it inside a real statement means anything
GRADES = ("exact", "template", "tag", "part", "likely")
SURE = ("exact", "template", "tag")
TAG_LINE_SLACK = 30   # a `codecop:<file>:<line>` tag names the line of the call; a call site of that file this many lines above still counts
COMMENT = re.compile(r"/\*.*?\*/|--[^\n]*", re.S)
STRING = re.compile(r"'(?:[^'\\]|\\.|'')*'")
TAIL = re.compile(r"\s+(?:format\s+\w+|settings\s+[\w\s=,.'?¤]+)\s*$", re.I)     # ¤: a setting name the server masked
TOKEN = re.compile(r"[a-z_][\w.]*|\?|«»|[^\s\w]")
MIN_FIXED = 40                  # characters of fixed text a template needs before its match means anything
MIN_FIXED_SHARE = 0.5
LIKELY = 0.85


def shape(sql: str, tables: list[str] | None = None) -> str:
    """The statement with everything that varies between executions removed."""
    s = COMMENT.sub(" ", sql or "")
    s = re.sub(r"«[^»]*»|…", FRAGMENT, s)                 # «expr» and … -> one fragment marker
    s = re.sub(r"\{\{.*?\}\}|\{%.*?%\}", FRAGMENT, s, flags=re.S)             # {{.Name}}, {% if %}: a template action in a .sql file
    s = TEMP_TABLE.sub("_tmp", s)                                            # an external-data temp table has a new name every run
    s = STRING.sub("?", s)
    s = re.sub(r"`\?`|\"\?\"", IDENT, s)                                     # an identifier the server masked
    s = re.sub(r"\{\w+\s*:[^{}]*\}", "?", s)                                 # {name:Type}
    s = re.sub(r"%\(\w+\)s|%s", "?", s)                                      # %(name)s, %s
    s = re.sub(r"\$\d+", "?", s)                                             # $1
    s = re.sub(r"(?<![:\w]):[A-Za-z_]\w*", "?", s)                           # :name, not ::cast
    s = re.sub(r"(?<![\w.?])-?\d+(?:\.\d+)?(?:e[+-]?\d+)?(?![\w.])", "?", s, flags=re.I)
    s = s.replace("`", "").replace('"', "").lower()
    for _ in range(3):
        s = TAIL.sub("", s.rstrip().rstrip(";"))
    for name in tables or []:                                                # db.table -> table
        if "." in name and not TEMP_TABLE.search(name):
            s = s.replace(name.lower().replace("`", ""), name.rsplit(".", 1)[-1].lower())
    s = re.sub(r"\bdefault\.|\bpublic\.", "", s)
    s = re.sub(r"\?\s*\.\.", "?", s)                                         # normalizeQuery's `?..`
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"\s*([(),=<>!+\-*/|\[\]])\s*", r"\1", s)
    prev = None
    while prev != s:                                                         # (?,?,?) and (?) -> ?
        prev = s
        s = re.sub(r"\?(?:,\?)+", "?", s)
        s = re.sub(r"\(\?\)", "?", s)
        s = re.sub(r"\[\?\]", "?", s)
    s = re.sub(r"\blimit \?(?:,\?| offset \?)?", "limit ?", s)
    s = re.sub(r"\s*\?\s*", "?", s)                                         # `in (?)` and `in ?` are the same
    s = re.sub(r"\s*" + FRAGMENT + r"\s*", FRAGMENT, s)
    return s.strip()


def loose(shape_text: str) -> str:
    """A shape without what the server changes when it logs a statement from its parsed form rather than as sent:
    parentheses, AS, ASC, _CAST around a typed parameter, and toDateTime/toDate around a bound time value."""
    s = shape_text.replace("_cast?", "?")
    s = re.sub(r"\bto(?:datetime(?:64)?|date(?:32)?)\?", "?", s)
    s = s.replace("!=", "<>")
    s = re.sub(r"[()]", " ", s)
    s = re.sub(r"\bas\b|\basc\b", " ", s)            # the parsed form writes AS before every alias and ASC after every sort key
    return re.sub(r"\s+", "", s)


def short_tables(names: list[str]) -> frozenset[str]:
    """Table names without database, quotes or case. Temp tables and names only known at run time are left out."""
    return frozenset(n.rsplit(".", 1)[-1].lower().strip("`\"") for n in names or []
                     if n and not n.startswith("?") and "«" not in n and "…" not in n and "_tmp_" not in n)


def tables_in(shape_text: str) -> frozenset[str]:
    """Table names after FROM and JOIN in a shape (the real side has no parsed table list for Postgres)."""
    return frozenset(m.rsplit(".", 1)[-1] for m in re.findall(r"\b(?:from|join)\s*([a-z_][\w.]*)", shape_text))


def _template(shape_text: str) -> tuple[re.Pattern, int] | None:
    parts = shape_text.split(FRAGMENT)
    fixed = sum(len(p) for p in parts)
    if len(parts) < 2 or fixed < MIN_FIXED:
        return None
    return re.compile(".*?".join(re.escape(p) for p in parts), re.S), fixed


def _tokens(shape_text: str) -> frozenset[str]:
    return frozenset(TOKEN.findall(shape_text))


def sites_for_tag(tag: str, sites: list[dict]) -> list[dict]:
    """The call sites a call-site tag names (docs/query-tags.md): `<path>:<line>` (the file, or a path that ends with it, and
    the call site on that line or the nearest one above it within TAG_LINE_SLACK lines), or `<function>` (the call site's
    symbol, or its last part: `Repo.Find` is named by `Find`). Empty when the tag names nothing in this inventory."""
    tag = (tag or "").strip()
    m = re.fullmatch(r"(.+?):(\d+)", tag)
    if m:
        path, line = m.group(1).lstrip("./"), int(m.group(2))
        in_file = [s for s in sites if s.get("file") == path or str(s.get("file", "")).endswith("/" + path)]
        exact = [s for s in in_file if s.get("line") == line or (s.get("line", 0) <= line <= (s.get("end_line") or s.get("line", 0)))]
        if exact:
            return exact
        above = [s for s in in_file if 0 <= line - int(s.get("line") or 0) <= TAG_LINE_SLACK]
        return [max(above, key=lambda s: s["line"])] if above else []
    return [s for s in sites if s.get("symbol") and (s["symbol"] == tag or s["symbol"].rsplit(".", 1)[-1] == tag)]



def covered_hours(workload: dict):
    """The hours the query log really holds inside the requested window.

    A server keeps its log for a limited time, so a 24 h request can return 10 h of statements.
    Every per-day figure is scaled by this number, so it must be the span that was there, not the
    span that was asked for. Older pulled files recorded only the request; they are corrected here."""
    asked = workload.get("window_hours")
    first, last = workload.get("first_seen"), workload.get("last_seen")
    if not asked or not first or not last:
        return asked
    try:
        span = (datetime.fromisoformat(str(last)[:19]) - datetime.fromisoformat(str(first)[:19])).total_seconds() / 3600
    except ValueError:
        return asked
    if span < 0:
        return asked
    # under an hour of log says too little to scale to a day: call it an hour, the smallest honest unit
    return asked if span >= asked * 0.95 else max(round(span, 2), 1.0)

SPREAD_KEYS = ("spread", "no_result_share", "no_read_share", "selected_parts_per_run", "selected_marks_per_run",
               # added with the pruning, empty-run, repeat and column facts; absent when the pull did not have them
               "selected_parts_total_per_run", "selected_marks_total_per_run", "selected_ranges_per_run",
               "empty_run_bytes", "empty_run_rows", "result_run_bytes",
               "runs_per_statement", "active_minutes", "repeats_window_hours",
               "columns_read", "projections_used", "projection_run_share")
NAMES_PER_SITE = 200          # column and projection names a site carries (the pull caps them per shape already)


def spread_fields(qs: list[dict], executions: int) -> dict:
    """What a pull knows about the runs of these shapes beyond their mean. Empty for a pull that did not ask.

    `spread` {rows_read, bytes_read, rows_returned: [median, 90th, 99th percentile], method, shapes, of_executions}:
    quantiles can not be added up over shapes, so with several shapes they are those of the shape that read the most,
    and `of_executions` says what share of the runs that shape is. The shares of runs that returned or read nothing
    are counts, so they are exact over all the shapes. Parts and marks selected are averages weighted by runs."""
    out: dict = {}
    known = [q for q in qs if isinstance(q.get("spread"), dict)]
    if known and executions:
        lead = max(known, key=lambda q: (q.get("read_bytes") or 0, q.get("executions") or 0))
        sp = lead["spread"]
        out["spread"] = {"rows_read": list(sp["read_rows"]), "bytes_read": list(sp["read_bytes"]), "rows_returned": list(sp["result_rows"]),
                         "method": sp.get("method", ""), "shapes": len(qs), "of_executions": round(min(lead["executions"] / executions, 1.0), 4)}
        if len(known) == len(qs):
            out["no_result_share"] = round(min(sum(int(q["spread"].get("no_result_runs") or 0) for q in qs) / executions, 1.0), 4)
            out["no_read_share"] = round(min(sum(int(q["spread"].get("no_read_runs") or 0) for q in qs) / executions, 1.0), 4)
            # measured: the bytes and rows the runs that returned nothing read (sums, so they add up over shapes)
            if all("no_result_read_bytes" in q["spread"] for q in qs):
                out["empty_run_bytes"] = sum(int(q["spread"]["no_result_read_bytes"] or 0) for q in qs)
                out["empty_run_rows"] = sum(int(q["spread"].get("no_result_read_rows") or 0) for q in qs)
                out["result_run_bytes"] = sum(int(q["spread"].get("result_read_bytes") or 0) for q in qs)
    chosen = [q for q in qs if isinstance(q.get("selected"), dict) and q.get("executions")]
    if chosen:
        runs = sum(q["executions"] for q in chosen)
        out["selected_parts_per_run"] = round(sum(q["selected"]["parts_per_run"] * q["executions"] for q in chosen) / runs, 2)
        out["selected_marks_per_run"] = round(sum(q["selected"]["marks_per_run"] * q["executions"] for q in chosen) / runs, 2)
        for key, field in (("selected_parts_total_per_run", "parts_total_per_run"), ("selected_marks_total_per_run", "marks_total_per_run"),
                           ("selected_ranges_per_run", "ranges_per_run")):
            if all(q["selected"].get(field) is not None for q in chosen):       # null: the server does not count it
                out[key] = round(sum(q["selected"][field] * q["executions"] for q in chosen) / runs, 2)
    rep = [q["repeats"] for q in qs if isinstance(q.get("repeats"), dict)]
    if rep and len(rep) == len(qs) and sum(r.get("statements") or 0 for r in rep):
        # distinct statements of different shapes are different statements, so they add up; active minutes do not (two shapes
        # can share a minute): the busiest shape's
        out["runs_per_statement"] = round(sum(r.get("runs") or 0 for r in rep) / sum(r.get("statements") or 0 for r in rep), 2)
        out["active_minutes"] = max(int(r.get("minutes") or 0) for r in rep)
    cols = [q["columns"] for q in qs if isinstance(q.get("columns"), dict)]
    if cols:
        out["columns_read"] = sorted({c for x in cols for c in x.get("columns") or []})[:NAMES_PER_SITE]
        out["projections_used"] = sorted({p for x in cols for p in x.get("projections") or []})[:NAMES_PER_SITE]
        runs = sum(int(x.get("runs") or 0) for x in cols)
        if runs:
            out["projection_run_share"] = round(min(sum(int(x.get("projection_runs") or 0) for x in cols) / runs, 1.0), 4)
    return out


# what resource_fields adds to a site or query row (carried to observed candidates' production, observed.py)
RESOURCE_KEYS = ("max_memory", "avg_memory", "max_ms", "temp_blocks", "total_ms", "result_bytes", "resources")
RESOURCE_CONTEXT = ("resources", "memory", "failures", "pressure", "capacity", "facts", "settings", "temp")


def resource_fields(qs: list[dict], executions: int) -> dict:
    """What a pull knows about the CPU, memory, time and spill of these shapes, for a call site.

    Carried from every pull (they were dropped here before): `max_memory` (the most of any shape) and `avg_memory` (mean
    per run, weighted by runs) on ClickHouse; `max_ms` and `temp_blocks` (summed) on PostgreSQL. Under `resources`, from a
    pull with the resource statements: sums add up over shapes (CPU, memory held, spill, failures, waits), quantiles do not
    (those of the shape that read the most, as `spread`), threads are weighted by runs. Absent: not in the pull."""
    out: dict = {}
    if qs and all(q.get("max_memory") is not None for q in qs):
        out["max_memory"] = max(int(q["max_memory"]) for q in qs)
        if executions and all(q.get("avg_memory") is not None for q in qs):
            out["avg_memory"] = int(sum(float(q["avg_memory"]) * int(q.get("executions") or 0) for q in qs) / executions)
    if qs and any(q.get("max_ms") is not None for q in qs):
        out["max_ms"] = max(float(q.get("max_ms") or 0) for q in qs)
    if qs and all(q.get("result_bytes") is not None for q in qs):
        out["result_bytes"] = sum(int(q["result_bytes"]) for q in qs)     # ClickHouse: bytes of the results sent
    if qs and any(q.get("temp_blocks") is not None for q in qs):
        out["temp_blocks"] = sum(int(q.get("temp_blocks") or 0) for q in qs)
    lead = max(qs, key=lambda q: (q.get("read_bytes") or 0, q.get("executions") or 0)) if qs else {}
    res: dict = {}
    cpu = [q["cpu"] for q in qs if isinstance(q.get("cpu"), dict)]
    if cpu and len(cpu) == len(qs):
        c = {"user_us": sum(int(x.get("user_us") or 0) for x in cpu), "system_us": sum(int(x.get("system_us") or 0) for x in cpu),
             "counted": all(x.get("counted") for x in cpu), "source": cpu[0].get("source") or "profile_events"}
        if all(x.get("runs") is not None for x in cpu):
            c["runs"] = sum(int(x["runs"]) for x in cpu)
        lc = lead.get("cpu") or {}
        for k in ("q50_us", "q95_us"):
            if lc.get(k) is not None:
                c[k] = int(lc[k])
        if all(x.get("max_us") is not None for x in cpu):
            c["max_us"] = max(int(x["max_us"]) for x in cpu)
        for k in ("os_cpu_us", "cpu_wait_us", "io_wait_us"):
            if all(x.get(k) is not None for x in cpu):
                c[k] = sum(int(x[k]) for x in cpu)
        res["cpu"] = c
    mem = [q["memory"] for q in qs if isinstance(q.get("memory"), dict)]
    if mem and len(mem) == len(qs):
        lm = lead.get("memory") or {}
        res["memory"] = {**{k: int(lm[k]) for k in ("q50", "q95", "q99") if lm.get(k) is not None},
                         "max": max(int(x.get("max") or 0) for x in mem), "byte_ms": sum(float(x.get("byte_ms") or 0) for x in mem),
                         "of_executions": round(min(int(lead.get("executions") or 0) / executions, 1.0), 4) if executions else None}
    dur = [q["duration"] for q in qs if isinstance(q.get("duration"), dict)]
    if dur and len(dur) == len(qs):
        ld = lead.get("duration") or {}
        res["duration"] = {**{k: ld[k] for k in ("q50", "q95") if ld.get(k) is not None}, "max": max(float(x.get("max") or 0) for x in dur)}
    th = [(q["threads"], int(q.get("executions") or 0)) for q in qs if isinstance(q.get("threads"), dict)]
    if th and len(th) == len(qs) and sum(n for _, n in th):
        res["threads"] = {"avg": round(sum(float(t.get("avg") or 0) * n for t, n in th) / sum(n for _, n in th), 2),
                          "max": max(int(t.get("max") or 0) for t, _ in th), "kind": th[0][0].get("kind", "")}
    for key, fields in (("spill", ("runs", "bytes")), ("failures", ("runs", "memory_limit", "timeout"))):
        got = [q[key] for q in qs if isinstance(q.get(key), dict)]
        if got and (key == "failures" or len(got) == len(qs)):     # a shape with no failed run has no failures row
            res[key] = {f: sum(int(x.get(f) or 0) for x in got) for f in fields}
    for key in ("disk_read_bytes", "network_send_bytes", "plan_ms", "read_wait_ms", "write_wait_ms", "busy_ms", "temp_bytes", "wal_bytes",
                "major_faults"):
        if qs and all(q.get(key) is not None for q in qs):
            res[key] = sum(q[key] for q in qs)
    if res:
        out["resources"] = res
    return out


def with_repeat_window(fields: dict, workload: dict) -> dict:
    """The hours the repeat counts are over, beside them (it can be shorter than the window: the statement reads every text)."""
    hours = (workload.get("repeats") or {}).get("window_hours")
    return {**fields, "repeats_window_hours": hours} if "runs_per_statement" in fields and hours else fields


def match(inventory: dict, workload: dict, *, engine: str | None = None, include_tests: bool = False) -> dict:
    """Give every call site its real executions and read volume, and say which real statements match nothing."""
    engine = engine or workload.get("engine", "")
    hours = covered_hours(workload)
    queries = [q for q in workload.get("queries") or [] if q.get("text")]
    real = []
    for q in queries:
        text = shape(q["text"], q.get("tables"))
        real.append({"q": q, "shape": text, "loose": loose(text), "tables": short_tables(q.get("tables")) or tables_in(text), "tokens": None})
    by_shape: dict[str, list[dict]] = defaultdict(list)
    by_loose: dict[str, list[dict]] = defaultdict(list)
    for r in real:
        by_shape[r["shape"]].append(r)
        by_loose[r["loose"]].append(r)

    sites = [c for c in inventory.get("call_sites") or [] if c.get("sql") and (include_tests or not c.get("is_test"))
             and c.get("statement") in ("select", "insert", "update", "delete", "other", None)
             and (not c.get("engine") or c.get("engine") == engine)]
    matched: dict[str, dict] = {}               # site id -> {"grade", "hashes"}
    hit: dict[str, dict] = {}                   # hash -> {"grade", "sites", "how"}
    grade_rank = {g: i for i, g in enumerate(GRADES)}

    def link(site: dict, r: dict, grade: str, how: str = "") -> None:
        m = matched.setdefault(site["id"], {"grade": grade, "hashes": []})
        if grade_rank[grade] < grade_rank[m["grade"]]:
            m["grade"], m["hashes"] = grade, []
        if grade == m["grade"] and r["q"]["hash"] not in m["hashes"]:
            m["hashes"].append(r["q"]["hash"])
        h = hit.setdefault(r["q"]["hash"], {"grade": grade, "sites": [], "how": how})
        if grade_rank[grade] < grade_rank[h["grade"]]:
            h["grade"], h["sites"], h["how"] = grade, [], how
        if grade == h["grade"] and site["id"] not in h["sites"]:
            h["sites"].append(site["id"])

    def sure(r: dict) -> bool:
        return r["q"]["hash"] in hit and hit[r["q"]["hash"]]["grade"] in SURE

    shaped = [(site, shape(site["sql"], site.get("tables"))) for site in sites]
    whole: dict[str, list[dict]] = defaultdict(list)          # loose shape -> sites, for sites without fragments
    pending = []
    for site, text in shaped:
        if FRAGMENT in text:
            continue
        key = loose(text)
        whole[key].append(site)
        for r in by_shape.get(text, ()):
            link(site, r, "exact", "as written")
        if site["id"] not in matched:
            for r in by_loose.get(key, ()):
                link(site, r, "exact", "reformatted")
    # a real statement in which the server masked an identifier: every other character has to agree
    for r in real:
        if IDENT in r["loose"] and not sure(r):
            pattern = re.compile(r"[a-z_][\w.]*".join(re.escape(p) for p in r["loose"].split(IDENT)))
            for key, found in whole.items():
                if len(key) >= len(r["loose"]) and pattern.fullmatch(key):
                    for site in found:
                        link(site, r, "exact", "identifier")
    for site, text in shaped:
        if FRAGMENT not in text:
            if site["id"] not in matched:
                pending.append((site, text))
            continue
        tpl = _template(loose(text))
        found = False
        if tpl is not None:
            pattern, fixed = tpl
            wanted = short_tables(site.get("tables"))
            for r in real:
                if wanted and r["tables"] and not (wanted & r["tables"]):
                    continue
                if fixed >= MIN_FIXED_SHARE * len(r["loose"]) and pattern.fullmatch(r["loose"]):
                    link(site, r, "template", "fragments")
                    found = True
        if not found:
            pending.append((site, text))
    # tag: the application tagged the statement with its call site (log_comment `codecop:<tag>`, pulled by ch.workload.tags).
    # It places a statement whose text matched nothing for sure; a tag that names nothing here is left as it is.
    # A call site with no SQL text at all (an unresolved argument, a builder) can be placed this way, and only this way.
    taggable = [c for c in inventory.get("call_sites") or [] if (include_tests or not c.get("is_test"))
                and (not c.get("engine") or c.get("engine") == engine)]
    for r in real:
        if sure(r):
            continue
        for t in sorted(r["q"].get("tags") or [], key=lambda t: -int(t.get("executions") or 0)):
            for site in sites_for_tag(t.get("tag", ""), taggable):
                link(site, r, "tag", t["tag"])
    # part: a call site whose whole SQL sits inside a longer real statement that nothing matched for sure
    open_real = [r for r in real if not sure(r)]
    for key, found in whole.items():
        if len(key) < MIN_PART:
            continue
        for r in open_real:
            if len(r["loose"]) > len(key) and key in r["loose"]:
                for site in found:
                    if site["id"] not in matched or matched[site["id"]]["grade"] not in SURE:
                        link(site, r, "part", "contained")
    # likely: only for sites and statements nothing better matched
    for r in real:
        r["tokens"] = _tokens(r["shape"])
    for site, text in pending:
        if site["id"] in matched:
            continue
        wanted = short_tables(site.get("tables"))
        tokens = _tokens(text.replace(FRAGMENT, " "))
        if not wanted or len(tokens) < 8:
            continue
        best, best_score = None, LIKELY
        for r in real:
            if r["q"]["hash"] in hit and hit[r["q"]["hash"]]["grade"] != "likely":
                continue
            if r["tables"] != wanted:
                continue
            union = len(tokens | r["tokens"])
            score = len(tokens & r["tokens"]) / union if union else 0.0
            if score >= best_score:
                best, best_score = r, score
        if best is not None:
            link(site, best, "likely", "tokens")

    by_hash = {q["hash"]: q for q in queries}
    kinds = {q["hash"]: classify(q["text"]) for q in queries}
    days = (hours / 24.0) if hours else None
    totals = (workload.get("totals") or {}).get("select") or {}
    total_bytes = int(totals.get("read_bytes") or 0) or sum(q["read_bytes"] for q in queries)
    total_exec = int(totals.get("executions") or 0) or sum(q["executions"] for q in queries)
    site_rows = {}
    for site_id, m in matched.items():
        qs = [by_hash[h] for h in m["hashes"]]
        executions = sum(q["executions"] for q in qs)
        read_bytes = sum(q["read_bytes"] for q in qs)
        site_rows[site_id] = {
            "match": m["grade"], "shapes": len(qs), "hashes": m["hashes"][:20],
            "executions": executions, "executions_per_day": round(executions / days, 1) if days else None,
            "read_bytes": read_bytes, "read_rows": sum(q["read_rows"] for q in qs), "total_ms": sum(q["total_ms"] for q in qs),
            "avg_ms": round(sum(q["total_ms"] for q in qs) / executions, 1) if executions else 0.0,
            "p95_ms": max((q.get("p95_ms") or 0) for q in qs) if qs else 0,
            "avg_read_bytes": int(read_bytes / executions) if executions else 0,
            "share_of_read_bytes": round(read_bytes / total_bytes, 6) if total_bytes else 0.0,
            "rank_by_bytes": min(q["rank_by_bytes"] for q in qs),
            "result_rows": sum(int(q.get("result_rows") or 0) for q in qs) if all("result_rows" in q for q in qs) else None,
            # per run: what is read against what is returned (see ratios.py). Aggregate only when every matched shape is one.
            **ratios(sum(q["read_rows"] for q in qs), read_bytes,
                     sum(int(q.get("result_rows") or 0) for q in qs) if all("result_rows" in q for q in qs) else None, executions,
                     sum(int(q["result_bytes"]) for q in qs) if qs and all(q.get("result_bytes") is not None for q in qs) else None),
            "aggregate": bool(qs) and all(kinds[q["hash"]]["aggregate"] for q in qs),
            "aggregate_kind": next(iter({kinds[q["hash"]]["aggregate_kind"] for q in qs}), "") if len({kinds[q["hash"]]["aggregate_kind"] for q in qs}) == 1 else "",
            **with_repeat_window(spread_fields(qs, executions), workload),
            **resource_fields(qs, executions),
        }

    def rate(grades: tuple[str, ...]) -> dict:
        qs = [q for q in queries if q["hash"] in hit and hit[q["hash"]]["grade"] in grades]
        return {"shapes": len(qs), "executions": sum(q["executions"] for q in qs), "read_bytes": sum(q["read_bytes"] for q in qs)}

    top_bytes = sum(q["read_bytes"] for q in queries)
    top_exec = sum(q["executions"] for q in queries)
    rates = {g: rate((g,)) for g in GRADES}
    rates["any"] = rate(GRADES)
    rates["sure"] = rate(SURE)
    for r in rates.values():
        r["share_of_top_read_bytes"] = round(r["read_bytes"] / top_bytes, 4) if top_bytes else 0.0
        r["share_of_top_executions"] = round(r["executions"] / top_exec, 4) if top_exec else 0.0
        r["share_of_all_read_bytes"] = round(r["read_bytes"] / total_bytes, 4) if total_bytes else 0.0
        r["share_of_all_executions"] = round(r["executions"] / total_exec, 4) if total_exec else 0.0
    return {
        "schema_version": 1, "engine": engine, "window_hours": hours, "since": workload.get("since", ""),
        "workload": {"shapes_with_text": len(queries), "shapes_total": int(totals.get("shapes") or 0), "executions": total_exec,
                     "read_bytes": total_bytes, "top_read_bytes": top_bytes, "top_executions": top_exec,
                     "top_share_of_all_read_bytes": round(top_bytes / total_bytes, 4) if total_bytes else 0.0},
        # the resource facts of the whole pull (window, totals, pressure, capacity, which facts it has): absent before them
        **{k: workload[k] for k in RESOURCE_CONTEXT if isinstance(workload.get(k), dict)},
        "sites_considered": len(sites),
        # call sites of this engine that hold no SQL text (an unresolved argument, a wrapper's parameter): nothing to match
        "sites_without_text": sum(1 for c in inventory.get("call_sites") or [] if not (c.get("sql") or "").strip()
                                  and (include_tests or not c.get("is_test")) and c.get("engine") == engine),
        "sites_matched": {g: sum(1 for m in matched.values() if m["grade"] == g) for g in GRADES},
        "exact_how": {how: sum(1 for h in hit.values() if h["grade"] == "exact" and h["how"] == how)
                      for how in ("as written", "reformatted", "identifier")},
        "rates": rates,
        "sites": site_rows,
        "queries": [{"hash": q["hash"], "match": hit[q["hash"]]["grade"] if q["hash"] in hit else "none",
                     "how": hit[q["hash"]]["how"] if q["hash"] in hit else "",
                     "site_ids": hit[q["hash"]]["sites"][:20] if q["hash"] in hit else [],
                     "executions": q["executions"], "read_bytes": q["read_bytes"], "read_rows": q["read_rows"], "total_ms": q["total_ms"],
                     "avg_ms": q["avg_ms"], "p95_ms": q.get("p95_ms"), "rank_by_bytes": q["rank_by_bytes"],
                     "result_rows": q.get("result_rows"),
                     **ratios(q["read_rows"], q["read_bytes"], q.get("result_rows"), q["executions"], q.get("result_bytes")), **kinds[q["hash"]],
                     **with_repeat_window(spread_fields([q], q["executions"]), workload),
                     **resource_fields([q], q["executions"]),
                     # the call-site tags the application set on it (ch.workload.tags): text that matched codecop:<tag> only
                     **({"tags": [t["tag"] for t in q["tags"]][:10]} if q.get("tags") else {}),
                     **({"labelled_in_text": True} if q.get("labelled_in_text") else {}),
                     "tables": sorted(short_tables(q.get("tables")) or tables_in(shape(q["text"])))} for q in queries],
    }


def site_load(matchdata: dict | None, sure_only: bool = True) -> dict[str, dict]:
    """site id -> its measured load, for scoring. `likely` matches are left out unless asked for."""
    if not matchdata:
        return {}
    return {sid: row for sid, row in (matchdata.get("sites") or {}).items() if not sure_only or row["match"] in SURE}


def match_many(inventories: dict[str, dict], workload: dict, *, engine: str | None = None) -> dict:
    """One workload against several repositories: a database is usually shared.

    Returns each repository's own match and the union: for every real statement its best grade and the repositories
    that reach it, so the share that no scanned repository accounts for is counted once."""
    per = {name: match(inv, workload, engine=engine) for name, inv in inventories.items()}
    rank = {g: i for i, g in enumerate(GRADES)}
    best: dict[str, dict] = {}
    for name, m in per.items():
        files = {c["id"]: f"{c['file']}:{c['line']}" for c in inventories[name].get("call_sites") or [] if c.get("id")}
        for q in m["queries"]:
            b = best.setdefault(q["hash"], {**q, "match": "none", "how": "", "repos": [], "sites": []})
            if q["match"] == "none":
                continue
            if b["match"] == "none" or rank[q["match"]] < rank[b["match"]]:
                b.update(match=q["match"], how=q["how"], repos=[], sites=[])
            if q["match"] == b["match"]:
                b["repos"].append(name)
                b["sites"].extend(f"{name}: {files.get(sid, sid)}" for sid in q["site_ids"][:5])
    queries = sorted(best.values(), key=lambda q: -q["read_bytes"])
    for q in queries:
        q.pop("site_ids", None)
    first = next(iter(per.values()), {"workload": {}, "window_hours": None})
    total = first["workload"].get("read_bytes") or 0
    total_exec = first["workload"].get("executions") or 0

    def part(grades: tuple[str, ...]) -> dict:
        rows = [q for q in queries if q["match"] in grades]
        b, n = sum(q["read_bytes"] for q in rows), sum(q["executions"] for q in rows)
        return {"shapes": len(rows), "read_bytes": b, "executions": n, "share_of_all_read_bytes": round(b / total, 4) if total else 0.0,
                "share_of_all_executions": round(n / total_exec, 4) if total_exec else 0.0}

    return {
        "schema_version": 1, "engine": engine or workload.get("engine", ""), "window_hours": first.get("window_hours"),
        "workload": first["workload"],
        "repositories": {name: {"sites_matched": m["sites_matched"], "rates": {k: m["rates"][k] for k in ("sure", "part", "likely")}}
                         for name, m in per.items()},
        "union": {**{g: part((g,)) for g in GRADES}, "sure": part(SURE), "none": part(("none",))},
        "queries": queries,
    }
