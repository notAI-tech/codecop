"""Waste in how queries are called: loops, repeats and polls, as patterns with evidence.

A pattern is a way a query is called that multiplies its work, read from the inventory's loops (`loop_context`) and,
when a real database was pulled (`codecop db pull`), from the measured workload. It is a candidate with evidence, never a
win: removing it is a code change (or a change of schedule, or a cache) that the developer or their coding agent makes,
and what CodeCop can prove about that change is stated with it (`changes`).

Kinds, from the code (no agent, no network):

  n_plus_one     a query per item of a loop whose collection is another query's result (the driver), and the query
                 takes the item. One query for all items (IN, or a join into the driver) does the same work.
  per_item       a query per item of a loop over anything else (a parameter, a field, a list built in code, a long
                 literal list), taking the item: batchable by IN or a join.
  fan_out        a query per item of a loop, inside which a step through time (or a fixed count) repeats it again:
                 items x windows.
  same_input     a query inside a loop that does not take the loop's variable: the same statement every turn.
  poll           a query inside a loop that waits between passes (a sleep, a ticker): how often it runs is the
                 cost. A trade-off against freshness, never a verified win.

Kinds, from the measured workload (each shape counted once; see `accounting`):

  fires_together shapes whose run counts agree within a tolerance: the signature of one loop or one run that sends
                 them all. "In production only" unless their call sites share a pattern or a function.
  hot_small      a shape run very often that returns few rows: a lookup, a probe or a poll. Rarely a cache.
  heavy_aggregate an aggregate run often that reads a lot each time: a rollup is a trade-off.
  large_result   a shape that hands many rows to the application per run: what the code does with them decides.
  offset_paging  OFFSET paging measured in production: depth is a parameter, not in the log.

Set aside (counted, not patterns): a loop that already batches (`chunk`), a retry, a long-running worker loop, a
short literal list, a lone step through time, a loop of unknown kind.

Confidence is three states in words: `code_and_production` (the structure is in the code and the counts agree with
it), `production_only` (shapes fire together; no code located), `code_only` (no measurement, or the log disagrees:
`notes` says which). The code side is `verified` only when every caller hop and the driver were resolved by a call
the code makes and the query is known to take (or not take) the loop's variable; otherwise `guessed`.

Thresholds are settings under `[patterns]` in codecop.toml (DEFAULTS). Nothing here sends SQL text, a database or a host
name: patterns name call sites by id, file, line and function (already in the inventory) and carry counts.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone

SCHEMA_VERSION = 1

DEFAULTS = {
    "max_hop": 10,                      # caller hops between a loop and its query that are considered
    "max_loop_lines": 400,              # lines of a loop read from the source to tell a retry or a guarded branch
    "fixed_min_items": 20,              # a literal list or count shorter than this is bounded and small: set aside
    "max_members": 50,                  # call sites listed per pattern (`member_count` keeps the full number)
    # a loop whose turn reaches statements in at least this many functions, some at least pipeline_min_hop calls down,
    # runs a whole job per item (sync one account, run one ETL): batching a statement is not the change; set aside
    "pipeline_min_functions": 5,
    "pipeline_min_hop": 3,
    "agree_tolerance": 0.25,            # measured per-turn ratio within this share of the code's figure: they agree
    "together_tolerance": 0.01,         # run counts within 1% of each other fire together
    "together_min_runs": 500,           # shapes run fewer times are not grouped
    "hot_min_runs": 1000,               # hot, small result
    "hot_max_rows": 10,
    "aggregate_min_runs": 100,          # heavy aggregate
    "aggregate_min_bytes_per_run": 10_000_000,
    "large_result_rows": 10_000,        # rows returned per run
    "report_detail": 30,                # patterns whose loop report.html draws (the table lists every one)
}

STATIC_KINDS = ("n_plus_one", "fan_out", "per_item", "same_input", "poll", "per_item_write")
MEASURED_KINDS = ("fires_together", "hot_small", "heavy_aggregate", "large_result", "offset_paging")
KINDS = STATIC_KINDS + MEASURED_KINDS
KIND_LABEL = {
    "n_plus_one": "Query per row of another query", "fan_out": "Query per item and per window", "per_item": "Query per item of a list",
    "same_input": "Same query every turn", "poll": "Query in a polling loop", "fires_together": "Queries that fire together",
    "hot_small": "Hot query, tiny result", "heavy_aggregate": "Heavy aggregate recomputed", "large_result": "Large result handed to the code",
    "offset_paging": "OFFSET paging", "per_item_write": "Write per item of a loop",
}
# what a change that removes the pattern touches, and what CodeCop could ever call verified about it
CHANGES = {
    "n_plus_one": [("batch_into_one_query", "code", "data_side_verifiable"), ("join_into_driver", "code", "data_side_verifiable")],
    "per_item": [("batch_into_one_query", "code", "data_side_verifiable")],
    "fan_out": [("batch_into_one_query", "code", "data_side_verifiable"), ("read_only_what_changed", "code", "evidence_only"),
                ("run_less_often", "frequency", "trade_off")],
    "same_input": [("move_out_of_loop", "code", "evidence_only")],
    "poll": [("cheaper_probe", "query", "data_side_verifiable"), ("longer_interval_or_push", "frequency", "trade_off")],
    "fires_together": [("one_pass", "code", "data_side_verifiable"), ("run_less_often", "frequency", "trade_off")],
    "hot_small": [("cache_or_dictionary", "source", "trade_off"), ("run_less_often", "frequency", "trade_off")],
    "heavy_aggregate": [("rollup_or_materialized_view", "source", "trade_off")],
    "large_result": [("filter_in_query", "query", "data_side_verifiable")],
    "offset_paging": [("keyset_paging", "code", "data_side_verifiable")],
    "per_item_write": [("batch_into_one_statement", "code", "data_side_verifiable")],
}
# what no data CodeCop reads today can say, per kind
UNKNOWNS = {
    "n_plus_one": ["batched_query_not_benchmarked"], "per_item": ["batched_query_not_benchmarked", "items_per_turn"],
    "fan_out": ["batched_query_not_benchmarked", "how_often_the_data_changes"],
    "same_input": ["repeated_parameters"], "poll": ["how_often_the_data_changes", "senders"],
    "fires_together": ["which_loop"], "hot_small": ["repeated_parameters", "how_often_the_data_changes"],
    "heavy_aggregate": ["how_often_the_data_changes"], "large_result": ["what_the_code_does_with_rows"], "offset_paging": ["page_depth"],
    "per_item_write": ["items_per_turn"],
}
# a call that adds the statement to a batch the code sends once afterwards: the loop builds one round trip, not one per turn
QUEUED = re.compile(r"(?:^|\.)(?:Queue|addBatch|AddBatch)$")
SET_ASIDE = ("already_batches", "retry", "leaves_when_done", "long_running", "small_fixed_list", "time_steps_only", "unknown_loop",
             "loop_writes", "loaded_once_per_instance", "guarded_by_loop_variable", "loop_variable_may_reach", "runs_once_then_leaves",
             "one_off_code", "runs_a_pipeline")
READS = ("select",)
WRITES = ("insert", "update", "delete", "upsert", "merge", "replace")
POLL_BASES = ("waits between passes", "ranges over a ticker", "waits on a channel")
RETRY_BASES = ("named as a retry", "tries again when a pass fails")
RETRY_WORDS = re.compile(r"\b(?:retr(?:y|ies|ied|ying)\w*|\w*[Rr]etr(?:y|ies)\w*|tries|attempts?|backoff|isRepeatableError)\b")
BREAK_WORDS = re.compile(r"\b(?:break|return)\b")
CONFIDENCE = ("code_and_production", "production_only", "code_only")
WATERMARK = re.compile(r"\b[\w.`\"]*(?:updated|modified|changed|created|inserted|time|_at|ts|version|seq|id)\w*[`\"]?\s*>=?\s*(?:\?|\$\d+|\{)", re.I)


LIST_DEFAULTS = {
    "one_off_roles": ["migration"],     # code that runs once (a data migration): its loops are counted, not patterns
}


def settings_of(config: dict | None) -> dict:
    """The `[patterns]` table of codecop.toml over the defaults. Values of the wrong type are ignored."""
    out = {**DEFAULTS, **{k: list(v) for k, v in LIST_DEFAULTS.items()}}
    for k, v in (config or {}).items():
        if k in DEFAULTS and isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = type(DEFAULTS[k])(v)
        elif k in LIST_DEFAULTS and isinstance(v, list) and all(isinstance(x, str) for x in v):
            out[k] = list(v)
    return out


class Source:
    """Reads a loop's text from the repository, when it is there, to tell a retry from a poll and a branch taken for one
    item from a repeated query. Without the repository every answer is None and nothing is refined."""

    def __init__(self, root, max_lines: int):
        from pathlib import Path
        self.root = Path(root) if root else None
        self.max_lines = max_lines
        self._files: dict[str, list[str] | None] = {}

    def lines(self, rel: str) -> list[str] | None:
        if self.root is None or not rel:
            return None
        if rel not in self._files:
            try:
                p = (self.root / rel).resolve()
                if self.root.resolve() not in p.parents:
                    self._files[rel] = None
                else:
                    self._files[rel] = p.read_text(errors="replace").splitlines()
            except OSError:
                self._files[rel] = None
            if len(self._files) > 256:
                self._files.pop(next(iter(self._files)))
        return self._files.get(rel)

    def loop(self, rel: str, line: int) -> tuple[int, int, str] | None:
        """(first line, last line, text) of the loop that starts at `line`: braces counted, or indentation for Python."""
        ls = self.lines(rel)
        if not ls or not (1 <= line <= len(ls)):
            return None
        start = line - 1
        if rel.endswith(".py"):
            indent = len(ls[start]) - len(ls[start].lstrip())
            end = start
            for i in range(start + 1, min(len(ls), start + self.max_lines)):
                t = ls[i]
                if t.strip() and len(t) - len(t.lstrip()) <= indent:
                    break
                end = i
            return start + 1, end + 1, "\n".join(ls[start:end + 1])
        depth, opened = 0, False
        for i in range(start, min(len(ls), start + self.max_lines)):
            t = re.sub(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|`[^`]*`|//.*$', "", ls[i])
            for ch in t:
                if ch == "{":
                    depth += 1
                    opened = True
                elif ch == "}":
                    depth -= 1
            if opened and depth <= 0:
                return start + 1, i + 1, "\n".join(ls[start:i + 1])
            if not opened and i > start + 3:
                return None
        return None


def _fp(*parts) -> str:
    return "pat_" + hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:12]


def _ids(driver) -> list[str]:
    if isinstance(driver, dict):
        return [str(x) for x in driver.get("site_ids") or []]
    if isinstance(driver, list):
        return [str(x) for x in driver]
    if isinstance(driver, str):
        return [driver]
    return []


def _set_aside_reason(loop: dict, fixed_min: int) -> str | None:
    kind, basis = loop.get("kind"), loop.get("kind_basis") or ""
    if kind == "chunk":
        return "already_batches"
    if kind == "retry-poll":
        if basis in POLL_BASES:
            return None
        return "retry" if basis in RETRY_BASES else "long_running"
    if kind == "fixed":
        return None if (loop.get("count") or 0) >= fixed_min else "small_fixed_list"
    if kind == "time-window":
        return "time_steps_only"
    if kind == "per-item":
        return None
    return "unknown_loop"


def _loop_key(loop: dict) -> tuple:
    return (loop.get("file") or "", int(loop.get("line") or 0))


def _guessed(loop: dict) -> list[str]:
    out = []
    if loop.get("verified") is False:
        out.append("guessed_call" if loop.get("form") != "framework" else "framework_calls_per_row")
    if loop.get("named_not_called_at_hop"):
        out.append("named_not_called")
    if loop.get("uses_loop_var") is None:
        out.append("loop_variable_not_traced")
    drv = loop.get("driver")
    if isinstance(drv, dict) and drv.get("verified") is False:
        out.append("driver_guessed")
    return out


def _bare_table(name) -> str:
    return re.sub(r'[`"\[\]]', "", str(name or "")).split(".")[-1].lower()


def _lazy_assumed(site: dict) -> bool:
    """A lazy ORM load whose instances were loaded outside the function, so whether that query eager-loads the
    relationship was assumed, not read (discover's `low` confidence): the caller's query may well have `joinedload`
    for it. Such a member is guessed, not traced."""
    o = site.get("orm") or {}
    return o.get("operation") == "lazy_load" and str(o.get("confidence") or "").lower() == "low"


_MARK_VAR = re.compile(r"«[A-Za-z_]\w*\.")


def _same_lazy_read(site: dict, rows: list[dict], by_id: dict) -> dict | None:
    """The member already listed that reads the same relation lazily as this site, in another function of the same loop
    (the loop and a helper it passes the row to, or two such helpers): the same statement but for the row's name."""
    if (site.get("orm") or {}).get("operation") != "lazy_load":
        return None
    sql = _MARK_VAR.sub("«", site.get("sql") or "")
    for m in rows:
        o = by_id.get(m.get("site_id")) or {}
        if (o.get("orm") or {}).get("operation") == "lazy_load" and (o.get("file"), o.get("symbol")) != (site.get("file"), site.get("symbol")) \
                and _MARK_VAR.sub("«", o.get("sql") or "") == sql:
            return m
    return None


def _trace_rank(loop: dict) -> tuple:
    """How well one member's path to a loop is traced, best first: resolved calls, the item followed to the query, the
    nearest hop."""
    return (loop.get("verified") is False, bool(loop.get("named_not_called_at_hop")), loop.get("uses_loop_var") is not True,
            int(loop.get("hop") or 0))


def _entry_points(site: dict, n: int = 3) -> list[dict]:
    out = []
    for o in site.get("origins") or []:
        if o.get("kind") in (None, "test"):
            continue
        out.append({"kind": o.get("kind"), "name": o.get("name"), "file": o.get("file"), "line": o.get("line")})
        if len(out) >= n:
            break
    return out


# --------------------------------------------------------------------------- measured side

def workloads_in(db_dir) -> list["Workload"]:
    """The matched workload files a `codecop db pull` left in `db_dir` (db_match.json, db_workload.json), or none."""
    import json
    from pathlib import Path
    d = Path(db_dir)
    match = d / "db_match.json"
    if not match.exists():
        return []
    try:
        matchdata = json.loads(match.read_text())
        wl = d / "db_workload.json"
        workload = json.loads(wl.read_text()) if wl.exists() else None
    except (OSError, ValueError):
        return []
    return Workload.load(matchdata, workload)


class Workload:
    """The matched real workload of one engine, read from db_match.json (and the shape texts in db_workload.json, read
    here only to classify a shape; never written out)."""

    def __init__(self, engine: str, match: dict, texts: dict[str, str], kinds: dict[str, str]):
        self.engine = engine
        self.window_hours = match.get("window_hours")
        self.total_bytes = int((match.get("workload") or {}).get("read_bytes") or 0)
        self.total_runs = int((match.get("workload") or {}).get("executions") or 0)
        self.sites = {sid: row for sid, row in (match.get("sites") or {}).items() if row.get("match") in ("exact", "template")}
        self.queries = [q for q in match.get("queries") or [] if kinds.get(str(q.get("hash")), "select") == "select"]
        self.texts = texts

    @classmethod
    def load(cls, matchdata: dict | None, workload: dict | None) -> list["Workload"]:
        out = []
        for engine, m in ((matchdata or {}).get("engines") or {}).items():
            conn = ((workload or {}).get("connections") or {}).get(engine) or {}
            texts = {str(q.get("hash")): q.get("text") or "" for q in conn.get("queries") or []}
            kinds = {str(q.get("hash")): q.get("kind") or "select" for q in conn.get("queries") or []}
            out.append(cls(engine, m, texts, kinds))
        return out


def _empty_share_at_least(q: dict) -> dict:
    """PostgreSQL's pg_stat_statements has no per-run rows, only a total: at least 1 - rows / calls of the runs returned
    nothing (each run that returned something returned a row). {} when the pull has the share itself, or no rows."""
    runs = int(q.get("executions") or 0)
    if q.get("no_result_share") is not None or not runs or q.get("result_rows") is None or q.get("spread"):
        return {}
    return {"no_result_share_at_least": round(max(0.0, 1.0 - int(q["result_rows"]) / runs), 6)}


def _measured_site(row: dict) -> dict:
    keep = ("match", "executions", "executions_per_day", "read_bytes", "share_of_read_bytes", "rows_returned_per_run",
            "bytes_read_per_run", "no_result_share", "aggregate")
    return {k: row[k] for k in keep if row.get(k) is not None}


def _measured_sum(rows: list[dict], total_bytes: int) -> dict | None:
    """Several call sites can be one shape: each shape is counted once."""
    if not rows:
        return None
    seen, runs, read = set(), 0, 0
    for r in rows:
        key = tuple(r.get("hashes") or ()) or id(r)
        if key in seen:
            continue
        seen.add(key)
        runs += int(r.get("executions") or 0)
        read += int(r.get("read_bytes") or 0)
    return {"shapes": len(seen), "executions": runs, "read_bytes": read,
            "share_of_read_bytes": round(read / total_bytes, 6) if total_bytes else None}


# --------------------------------------------------------------------------- detection

def _short(name) -> str:
    return re.split(r"[.:]", str(name or "").replace("(*", "").replace(")", ""))[-1]


ASSIGNED = re.compile(r"(?:\b(?:let|const|var|val|final)\s+(?:mut\s+)?|^\s*)\(?([A-Za-z_$][\w$]*(?:\s*,\s*[A-Za-z_$][\w$]*)*)\)?\s*(?::[^=\n]{0,60})?(?::=|(?<![=!<>])=(?!=))")
BRANCH = re.compile(r"\b(?:case|if|elif|switch|match|when)\b|\?|=>")
STOP_WORDS = re.compile(r"ctx|context|Done|done\(|shutdown|[Ss]top|cancel|[Kk]ill|closed|quit|[Ee]xit|terminat|signal|err\b|[Ee]rror|Err\(")
TIMER = re.compile(r"[Tt]icker|time\.After|[Ss]leep|setInterval|setTimeout|[Ii]nterval|tokio::time|schedule|[Pp]oll")
RECEIVE = re.compile(r"case\s+[\w, ]+:?=\s*<-|=\s*<-\s*[\w.]+|\.recv\(\)|\.Receive\(|\.consume|\.Next\(ctx")


def _target(lines: list[str], first: int, lp: dict, site: dict) -> int:
    """Index, in the loop's lines, of the query (hop 0) or of the call that leads to it; -1 when not found."""
    if int(lp.get("hop") or 0) == 0:
        return int(site.get("line") or 0) - first
    path = lp.get("path") or []
    callee = _short(path[-2]) if len(path) >= 2 else ""
    return next((i for i, t in enumerate(lines) if callee and re.search(r"\b%s\s*[(<]" % re.escape(callee), t)), -1)


def _same_input_doubt(src: Source, lp: dict, site: dict, traced: bool = False) -> str | None:
    """Why "the same query every turn" may not hold, read from the loop's text: the query (or the call to it) is under a
    branch on the loop's variable, mentions something the loop body assigns, or leaves the loop right after it runs."""
    got = src.loop(lp.get("file") or "", int(lp.get("line") or 0))
    if got is None:
        return None
    first, _, text = got
    lines = text.splitlines()
    target = _target(lines, first, lp, site)
    if not (0 < target < len(lines)):
        return None
    vars_ = [v for v in lp.get("vars") or [] if v and v != "_"]
    assigned = set(vars_)
    for t in lines[1:target]:
        for m in ASSIGNED.finditer(t):
            assigned.update(x.strip() for x in m.group(1).split(","))
    assigned = {a for a in assigned if len(a) > 1 and a not in ("err", "ok", "_")}
    if vars_:
        words = re.compile(r"\b(?:%s)\b" % "|".join(re.escape(v) for v in vars_))
        # a branch that only skips some items (`if !ok(f) { continue }`) filters the turns; the query still runs on each
        # of the others
        skips = lambda i: re.search(r"\bcontinue\b", " ".join(lines[i:i + 2])) is not None     # noqa: E731
        if any(BRANCH.search(t) and words.search(t) and not (i < target and skips(i)) for i, t in enumerate(lines[1:target + 1], 1)):
            return "guarded_by_loop_variable"
    call = " ".join(lines[target:target + 4])
    # traced (loophoist.item_never_reaches): what the call passes was followed to the statement and does not reach it
    if not traced and assigned and re.search(r"\b(?:%s)\b" % "|".join(re.escape(a) for a in assigned), call):
        return "loop_variable_may_reach"
    if any(re.match(r"\s*(?:return|break)\b", t) for t in lines[target:target + 3]):
        return "runs_once_then_leaves"
    return None


def _poll_doubt(src: Source, lp: dict, site: dict) -> str | None:
    """A loop that waits between passes is a poll only when it runs until it is stopped and waits on a timer. A loop
    that leaves once its work is done or once the query worked is a retry or a drain; one that waits for the next
    message runs the query per message (a consumer). Read from the loop's text when the repository is there; else a
    loop in a method of the same name as the one it calls is a wrapper that retries."""
    got = src.loop(lp.get("file") or "", int(lp.get("line") or 0))
    sql = str(site.get("sql") or "")
    if got is None:
        path = lp.get("path") or []
        if len(path) >= 2 and _short(path[-1]) == _short(path[-2]):
            return "retry"
        return None
    lines = got[2].splitlines()
    text = got[2]
    if RETRY_WORDS.search(text):
        return "retry"
    code = [re.sub(r"\s(?://|#).*$", "", t) for t in lines]
    leaves = [i for i, t in enumerate(code) if re.search(r"\b(?:break|return)\b", t)
              and not STOP_WORDS.search(t + " " + (code[i - 1] if i and re.search(r"\b(?:if|case|when|elif)\b", code[i - 1]) else ""))]
    if leaves:
        return "already_batches" if re.search(r"\blimit\b", sql, re.I) else "leaves_when_done"
    if RECEIVE.search(text) and not TIMER.search(text):
        return "long_running"
    return None


def _nested(inner: dict, outer: dict) -> bool:
    """`inner` runs inside `outer` on the same call path: its path is the start of the outer loop's path, or both are in
    one function and the inner one starts below."""
    hi, ho = int(inner.get("hop") or 0), int(outer.get("hop") or 0)
    if hi == ho:
        return inner.get("file") == outer.get("file") and inner.get("function") == outer.get("function") and \
            int(inner.get("line") or 0) > int(outer.get("line") or 0)
    if hi > ho:
        return False
    pi, po = inner.get("path") or [], outer.get("path") or []
    if hi == 0:
        return True         # the inner loop is in the query's own function, which every path above starts from
    return bool(pi) and po[:len(pi)] == pi


def detect(inventory: dict, settings: dict | None = None, workloads: list[Workload] | None = None, root=None) -> dict:
    """patterns.json: every pattern, what was set aside, and (with a workload) each measured byte assigned once.
    `root` is the repository: when given, a loop's own text is read to tell a retry or a guarded branch apart."""
    cfg = settings_of(settings)
    src = Source(root, cfg["max_loop_lines"])
    sites = [s for s in inventory.get("call_sites") or [] if not s.get("is_test")]
    by_id = {s.get("id"): s for s in sites}
    workloads = workloads or []
    writing_loops = {_loop_key(lp) for s in sites if s.get("statement") in WRITES for lp in s.get("loop_context") or []}
    written_in_loop: dict[tuple, set] = defaultdict(set)      # loop -> the tables a statement under it writes
    write_keys: dict[tuple, dict] = defaultdict(dict)         # loop -> table -> [how each write under it picks its rows]
    for s in sites:
        if s.get("statement") in WRITES:
            shape = _write_shape(s)
            for lp in s.get("loop_context") or []:
                written_in_loop[_loop_key(lp)].update(_bare_table(t) for t in (s.get("writes") or s.get("tables") or []))
                for t in (s.get("writes") or s.get("tables") or []):
                    write_keys[_loop_key(lp)].setdefault(_bare_table(t), []).append({"site_id": s.get("id"), "file": s.get("file"),
                                                                                       "line": s.get("line"), **shape})
    measured = {}
    for w in workloads:
        for sid, row in w.sites.items():
            measured.setdefault(sid, (w, row))

    # loops per (file, function), for an ordinal that does not move when a line does
    loop_lines: dict[tuple, set] = defaultdict(set)
    for s in sites:
        for lp in s.get("loop_context") or []:
            loop_lines[(lp.get("file") or "", lp.get("function") or "")].add(int(lp.get("line") or 0))

    def ordinal(lp: dict) -> int:
        lines = sorted(loop_lines[(lp.get("file") or "", lp.get("function") or "")])
        line = int(lp.get("line") or 0)
        return lines.index(line) if line in lines else 0

    from . import loophoist     # the same read every turn: the item shown not to reach the statement, and the narrow proof
    code = loophoist.Code(root, loophoist.settings_of(None)) if root else None
    groups: dict[tuple, dict] = {}
    set_aside: Counter = Counter()
    set_aside_loops: dict[str, set] = defaultdict(set)
    loops_seen: set = set()
    sites_in_loops = 0
    for s in sites:
        if s.get("statement") not in READS:
            continue
        lc = [lp for lp in s.get("loop_context") or [] if int(lp.get("hop") or 0) <= cfg["max_hop"]]
        if not lc:
            continue
        sites_in_loops += 1
        steps = [lp for lp in lc if lp.get("kind") in ("time-window", "fixed") and lp.get("uses_loop_var") is not False]
        one_off = s.get("role") in cfg["one_off_roles"]
        for lp in lc:
            key = _loop_key(lp)
            if s.get("id") in _ids(lp.get("driver")) or s.get("loop_collection") or \
                    (int(lp.get("hop") or 0) == 0 and key == (s.get("file"), int(s.get("line") or 0))):
                continue        # the query is what the loop walks: it runs once, before the loop
            loops_seen.add(key)
            if lp.get("uses_loop_var") is None and code is not None and lp.get("kind") not in ("chunk", "retry-poll") and \
                    loophoist.item_never_reaches(root, s, lp, code) is True:
                lp = {**lp, "uses_loop_var": False, "uses_basis": "arguments_traced"}
            reason = _set_aside_reason(lp, cfg["fixed_min_items"])
            if reason is None and QUEUED.search(str(s.get("sink") or "")):
                reason = "already_batches"      # queued into a batch sent once (pgx Batch.Queue, JDBC addBatch): no round trip per turn
            kind = None
            if lp.get("kind") == "retry-poll" and reason is None:
                kind = "poll"
                reason = _poll_doubt(src, lp, s)
            elif lp.get("uses_loop_var") is False and lp.get("kind") not in ("chunk", "retry-poll"):
                kind = "same_input"         # whatever the loop is, the statement does not change with it
                # a loop that writes: kept, and the pattern says when it writes a table the member reads (loophoist.assess);
                # a write elsewhere does not change what the member reads on the next turn
                wrote = written_in_loop.get(key, set()) & {_bare_table(t) for t in s.get("tables") or []} if key in writing_loops else set()
                reason = "loaded_once_per_instance" if (s.get("orm") or {}).get("operation") == "lazy_load" else \
                    _same_input_doubt(src, lp, s, traced=lp.get("uses_basis") == "arguments_traced")
                if reason is None and key in writing_loops and not wrote and lp.get("uses_basis") != "arguments_traced":
                    reason = "loop_writes"      # as before for a member discover traced: its loop writes other tables
            if one_off and reason is None:
                reason = "one_off_code"
            if reason is not None:
                set_aside[reason] += 1
                set_aside_loops[reason].add(key)
                continue
            if kind is not None:
                pass
            elif lp.get("kind") == "fixed":
                kind = "per_item"
            elif any(t.get("kind") == "time-window" and _nested(t, lp) for t in steps):
                kind = "fan_out"
            elif lp.get("source") == "query" and _ids(lp.get("driver")):
                kind = "n_plus_one"
            else:
                kind = "per_item"
            g = groups.setdefault((kind,) + key, {"kind": kind, "loop": lp, "members": [], "inner": {}})
            # the loop as the pattern states it is its best-traced member's view of it: whether the path to the loop
            # was resolved is a property of each member's path, so a member reached through guessed hops must not
            # mark the loop guessed for a member reached by resolved calls (a shape seen in langflow)
            if _trace_rank(lp) < _trace_rank(g["loop"]):
                g["loop"] = lp
            inner = [t for t in steps if kind == "fan_out" and _loop_key(t) != key and _nested(t, lp)]
            for t in inner:
                g["inner"].setdefault(_loop_key(t), t)
            g["members"].append((s, lp))

    patterns = []
    # writes per item of a loop (loopwrites.py): one INSERT, upsert or DELETE per item, under the same loop rules
    from . import loopwrites
    patterns += loopwrites.detect(sites, cfg, ordinal, set_aside, set_aside_loops)
    for p in patterns:
        _measure_static(p, [], None, measured, workloads, cfg)
    for (kind, file, line), g in groups.items():
        lp = g["loop"]
        members = g["members"]
        guessed_why: Counter = Counter()
        for _, mlp in members:
            guessed_why.update(set(_guessed(mlp)))
        all_guessed = Counter()
        for _, mlp in members:
            all_guessed[bool(_guessed(mlp))] += 1
        certain = all_guessed[False] > 0       # at least one member is reached by resolved calls only
        hops = [int(mlp.get("hop") or 0) for _, mlp in members]
        drv_ids = []
        for _, mlp in members:
            for i in _ids(mlp.get("driver")):
                if i not in drv_ids:
                    drv_ids.append(i)
        driver = None
        if kind in ("n_plus_one", "fan_out") and drv_ids:
            d0 = next((mlp.get("driver") for _, mlp in members if isinstance(mlp.get("driver"), dict)), {}) or {}
            driver = {"site_ids": drv_ids[:5], "via": d0.get("via"), "hops": d0.get("hops"),
                      "verified": d0.get("verified", True) is not False}
            ds = by_id.get(drv_ids[0])
            if ds is not None:
                driver.update(file=ds.get("file"), line=ds.get("line"), symbol=ds.get("symbol"), tables=ds.get("tables") or [])
        loops = [_loop_out(lp, ordinal(lp))]
        for t in sorted(g["inner"].values(), key=lambda t: (-int(t.get("hop") or 0), int(t.get("line") or 0))):
            loops.append(_loop_out(t, ordinal(t)))
        mrows = []
        for s, mlp in sorted(members, key=lambda m: (int(m[1].get("hop") or 0), m[0].get("file") or "", int(m[0].get("line") or 0))):
            m = {"site_id": s.get("id"), "file": s.get("file"), "line": s.get("line"), "symbol": s.get("symbol"),
                 "tables": s.get("tables") or [], "engine": s.get("engine") or "", "role": "per_turn", "hop": int(mlp.get("hop") or 0),
                 "depends_on_loop_var": mlp.get("uses_loop_var"), "verified": not _guessed(mlp) and not _lazy_assumed(s)}
            if _lazy_assumed(s):
                m["lazy_load"] = "eager_option_unknown"
                guessed_why["lazy_load_eager_unknown"] += 1
            if mlp.get("path"):
                m["path"] = [str(p) for p in mlp["path"]][:8]
            got = measured.get(s.get("id"))
            if got:
                m["measured"] = _measured_site(got[1])
            same = _same_lazy_read(s, mrows, by_id)
            if same is not None:
                # the ORM keeps a loaded relation on the row: read in the loop and in the helpers it hands the row to, it
                # is one query per item, listed once with every place that reads it
                same.setdefault("also_read_at", []).append(f"{s.get('file')}:{s.get('line')} {s.get('symbol') or ''}".strip())
                continue
            mrows.append(m)
        p = {"fingerprint": _fp(kind, file, lp.get("function") or "", ordinal(lp)), "kind": kind, "label": KIND_LABEL[kind],
             "engine": pattern_engine(mrows), "loops": loops, "driver": driver, "members": mrows[: cfg["max_members"]], "member_count": len(mrows),
             "member_places": len({(m["file"], m["line"]) for m in mrows}),
             "entry_points": _entry_points(members[0][0]),
             "code": {"evidence": "verified" if certain else "guessed", "hop_min": min(hops), "hop_max": max(hops),
                      "guessed_why": sorted(guessed_why)},
             "changes": [{"change": c, "touches": t, "proof": pr} for c, t, pr in CHANGES[kind]],
             "unknowns": list(UNKNOWNS[kind])}
        # the loop also writes a table its members read: a batched read ahead of the loop may not see what earlier
        # items wrote (the sandbox runs the reads alone, so it cannot show sameness for that)
        both = sorted(written_in_loop.get((file, line), set()) & {_bare_table(t) for m in mrows for t in m["tables"]})
        if both:
            p["loop_writes"] = both
            # how each write of those tables picks its rows (writes.analyse): the loop benchmark judges the batched read
            # against them (loopbench.results_doc)
            p["loop_write_keys"] = {t: write_keys.get((file, line), {}).get(t, [])[:20] for t in both}
        if kind == "same_input":
            p["hoist"] = loophoist.assess(p, by_id, code)
        _measure_static(p, members, driver, measured, workloads, cfg)
        patterns.append(p)

    kept = []
    for p in patterns:
        if _runs_a_pipeline(p, cfg):
            set_aside["runs_a_pipeline"] += p["member_count"]
            set_aside_loops["runs_a_pipeline"].add(_loop_key(p["loops"][0]))
        else:
            kept.append(p)
    patterns = kept
    seen_in: Counter = Counter(m["site_id"] for p in patterns for m in p["members"] if m.get("measured"))
    for p in patterns:
        if any(seen_in[m["site_id"]] > 1 for m in p["members"] if m.get("measured")):
            p["confidence_notes"].append("queries_shared_with_other_patterns")
    shape_owner = _shape_owner(patterns, measured)
    accounting = []
    for w in workloads:
        mp, acc = _measured_patterns(w, cfg, by_id, shape_owner)
        patterns.extend(mp)
        accounting.append(acc)

    patterns.sort(key=_order)
    for i, p in enumerate(patterns, 1):
        p["id"] = f"P-{i:03d}"
    by_kind = Counter(p["kind"] for p in patterns)
    by_conf = Counter(p["confidence"] for p in patterns)
    summary = {
        "select_sites_in_loops": sites_in_loops, "loops": len(loops_seen), "patterns": len(patterns),
        "write_sites_in_loops": len({m["site_id"] for p in patterns if p["kind"] == "per_item_write" for m in p["members"]}),
        "by_kind": {k: by_kind[k] for k in KINDS if by_kind[k]},
        "by_confidence": {k: by_conf[k] for k in CONFIDENCE if by_conf[k]},
        "code_verified": sum(1 for p in patterns if (p.get("code") or {}).get("evidence") == "verified"),
        "set_aside": {k: {"loops": len(set_aside_loops[k]), "sites": set_aside[k]} for k in SET_ASIDE if set_aside[k]},
        "measured_members": sum(1 for p in patterns for m in p["members"] if m.get("measured")),
    }
    return {"schema_version": SCHEMA_VERSION, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "settings": cfg, "window_hours": next((w.window_hours for w in workloads if w.window_hours), None),
            "summary": summary, "accounting": accounting, "patterns": patterns}


def _runs_a_pipeline(p: dict, cfg: dict) -> bool:
    """The loop's turn is a job, not a statement: its statements sit in many functions, some of them several calls down
    (pipeline_min_functions, pipeline_min_hop). One-hop and two-hop loops are never set aside by this."""
    members = p.get("members") or []
    functions = {(m.get("file"), m.get("symbol")) for m in members}
    return len(functions) >= cfg["pipeline_min_functions"] and max((int(m.get("hop") or 0) for m in members), default=0) >= cfg["pipeline_min_hop"]


def _write_shape(site: dict) -> dict:
    """{kind, eq: columns its WHERE fixes to one value} of a write statement, or {kind: unknown} when its text has run-time
    parts or does not parse (writes.py)."""
    from . import writes
    sql, _, why = writes.write_text(site, site.get("engine") or "postgres")
    info = writes.analyse(sql, site.get("engine") or "postgres") if sql else None
    if info is None:
        return {"kind": "unknown", "why": why or "does_not_parse"}
    return {"kind": info.get("kind"), "eq": sorted({c.lower() for c in (info.get("key") or {}).get("eq") or []})}


def pattern_engine(members: list[dict]) -> str:
    """The engine a pattern's statements run on: the one its members name, "" when none does, "mixed" for several."""
    found = {m.get("engine") for m in members if m.get("engine")}
    return next(iter(found)) if len(found) == 1 else ("mixed" if found else "")


def _loop_out(lp: dict, ordinal: int) -> dict:
    out = {"file": lp.get("file"), "line": lp.get("line"), "function": lp.get("function"), "ordinal": ordinal,
           "kind": lp.get("kind"), "kind_basis": lp.get("kind_basis"), "form": lp.get("form"), "hop": lp.get("hop", 0),
           "collection": lp.get("source"), "verified": lp.get("verified", True) is not False}
    if lp.get("over"):
        out["over"] = str(lp["over"])[:80]
    if lp.get("vars"):
        out["vars"] = list(lp["vars"])[:3]
    if lp.get("count") is not None:
        out["bound"] = lp["count"]
    return out


def _measure_static(p: dict, members, driver, measured, workloads, cfg) -> None:
    """Counts from the log beside the structure from the code, never multiplied together. A query's runs are those of
    every caller of that statement, not only of this loop (`basis: all_callers`)."""
    rows = [measured[s.get("id")][1] for s, _ in members if s.get("id") in measured]
    w = next((measured[s.get("id")][0] for s, _ in members if s.get("id") in measured), None)
    notes = []
    if not rows:
        p["measured"] = None
        p["confidence"] = "code_only"
        p["confidence_notes"] = ["no_workload"] if not workloads else ["not_in_the_log"]
        return
    m = _measured_sum(rows, w.total_bytes if w else 0)
    m["window_hours"] = w.window_hours if w else None
    m["basis"] = "all_callers"
    heaviest = max(rows, key=lambda r: int(r.get("read_bytes") or 0))
    m["no_result_share"] = heaviest.get("no_result_share")
    m["rows_returned_per_run"] = heaviest.get("rows_returned_per_run")
    agree = "not_derivable"
    if driver and driver.get("site_ids"):
        drow = next((measured[i][1] for i in driver["site_ids"] if i in measured), None)
        if drow and drow.get("executions"):
            per = int(heaviest.get("executions") or 0) / int(drow["executions"])
            m["driver_executions"] = int(drow["executions"])
            m["driver_rows_per_run"] = drow.get("rows_returned_per_run")
            m["executions_per_driver_run"] = round(per, 3)
            expect = drow.get("rows_returned_per_run")
            bounds = [lp.get("bound") for lp in p["loops"][1:]]
            if expect and all(bounds):
                for b in bounds:
                    expect *= b
                m["expected_per_driver_run"] = round(expect, 3)
                agree = "agree" if abs(per - expect) <= cfg["agree_tolerance"] * max(expect, 1) else "disagree"
            elif expect:
                notes.append("inner_bound_not_in_code")
        else:
            notes.append("driver_not_measured")
    m["code_and_log"] = agree
    if agree == "disagree":
        notes.append("log_disagrees_with_code")
    p["measured"] = m
    p["confidence"] = "code_only" if agree == "disagree" else "code_and_production"
    p["confidence_notes"] = notes


def _shape_owner(patterns: list[dict], measured) -> dict:
    """shape -> the first static pattern (in order) whose member runs it: each byte counted once."""
    owner = {}
    for p in sorted(patterns, key=_order):
        for m in p["members"]:
            got = measured.get(m["site_id"])
            if not got:
                continue
            w, row = got
            for h in row.get("hashes") or [m["site_id"]]:
                owner.setdefault((w.engine, str(h)), p["kind"])
    return owner


def _measured_patterns(w: Workload, cfg: dict, by_id: dict, owner: dict) -> tuple[list[dict], dict]:
    """Patterns the workload shows, and every measured shape assigned to the first pattern it fits."""
    shapes = []
    for q in w.queries:
        h = str(q.get("hash"))
        sids = [i for i in q.get("site_ids") or [] if q.get("match") in ("exact", "template")]
        shapes.append({"q": q, "hash": h, "sites": sids, "runs": int(q.get("executions") or 0), "bytes": int(q.get("read_bytes") or 0),
                       "rows": q.get("rows_returned_per_run"), "bpr": q.get("bytes_read_per_run"), "text": w.texts.get(h, "")})
    assigned: dict[str, str] = {}
    for s in shapes:
        if (w.engine, s["hash"]) in owner:
            assigned[s["hash"]] = owner[(w.engine, s["hash"])]
    out = []
    # fire together: run counts within the tolerance of the group's smallest
    hot = sorted((s for s in shapes if s["runs"] >= cfg["together_min_runs"] and s["hash"] not in assigned), key=lambda s: s["runs"])
    groups, cur = [], []
    for s in hot:
        if cur and s["runs"] > cur[0]["runs"] * (1 + cfg["together_tolerance"]):
            groups.append(cur)
            cur = []
        cur.append(s)
    if cur:
        groups.append(cur)
    for g in groups:
        if len(g) < 2:
            continue
        for s in g:
            assigned[s["hash"]] = "fires_together"
        out.append(_measured_pattern("fires_together", g, w, by_id, cfg))
    single: dict[tuple, list[dict]] = {}
    for s in shapes:
        if s["hash"] in assigned:
            continue
        rows = s["rows"]
        kind = None
        if s["runs"] >= cfg["hot_min_runs"] and rows is not None and rows <= cfg["hot_max_rows"]:
            kind = "hot_small"
        elif s["q"].get("aggregate") and s["runs"] >= cfg["aggregate_min_runs"] and (s["bpr"] or 0) >= cfg["aggregate_min_bytes_per_run"]:
            kind = "heavy_aggregate"
        elif rows is not None and rows >= cfg["large_result_rows"]:
            kind = "large_result"
        elif re.search(r"\boffset\s+(?:\?|\$\d+|\d)", s["text"], re.I):
            kind = "offset_paging"
        if kind is None:
            continue
        assigned[s["hash"]] = kind
        if s["sites"]:
            # Shapes of one kind sent by the same call sites are one pattern (the fingerprint is kind and call sites):
            # one site whose query the log records as two shapes is not two patterns under one fingerprint.
            single.setdefault((kind, tuple(sorted(s["sites"]))), []).append(s)
    out += [_measured_pattern(kind, group, w, by_id, cfg) for (kind, _), group in single.items()]
    # each byte once, in the order the patterns are assigned
    acc: dict[str, list] = {}
    for s in shapes:
        k = assigned.get(s["hash"], "no_signal")
        a = acc.setdefault(k, [0, 0, 0])
        a[0] += 1
        a[1] += s["runs"]
        a[2] += s["bytes"]
    order = list(STATIC_KINDS) + list(MEASURED_KINDS) + ["no_signal"]
    rows = [{"kind": k, "shapes": acc[k][0], "executions": acc[k][1], "read_bytes": acc[k][2],
             "share_of_read_bytes": round(acc[k][2] / w.total_bytes, 6) if w.total_bytes else None} for k in order if k in acc]
    kept = sum(s["bytes"] for s in shapes)
    return out, {"engine": w.engine, "window_hours": w.window_hours, "shapes": len(shapes), "read_bytes_total": w.total_bytes,
                 "read_bytes_in_shapes": kept, "executions_total": w.total_runs, "by_kind": rows}


def _measured_pattern(kind: str, shapes: list[dict], w: Workload, by_id: dict, cfg: dict) -> dict:
    sids = []
    for s in shapes:
        for i in s["sites"]:
            if i not in sids:
                sids.append(i)
    members = []
    for i in sids:
        site = by_id.get(i)
        if site is None:
            continue
        row = w.sites.get(i)
        members.append({"site_id": i, "file": site.get("file"), "line": site.get("line"), "symbol": site.get("symbol"),
                        "tables": site.get("tables") or [], "engine": site.get("engine") or "", "role": "per_turn" if kind == "fires_together" else "self",
                        **({"measured": _measured_site(row)} if row else {})})
    runs = sum(s["runs"] for s in shapes)
    read = sum(s["bytes"] for s in shapes)
    tables = sorted({t for s in shapes for t in _short_tables(s["q"].get("tables"))})
    heaviest = max(shapes, key=lambda s: s["bytes"])
    m = {"shapes": len(shapes), "executions": runs, "read_bytes": read,
         "share_of_read_bytes": round(read / w.total_bytes, 6) if w.total_bytes else None, "window_hours": w.window_hours,
         "rows_returned_per_run": heaviest["rows"], "bytes_read_per_run": heaviest["bpr"],
         "no_result_share": heaviest["q"].get("no_result_share"), "code_and_log": "not_derivable", **_empty_share_at_least(heaviest["q"])}
    if kind == "fires_together":
        m["runs_min"], m["runs_max"] = min(s["runs"] for s in shapes), max(s["runs"] for s in shapes)
        m["shapes_located"] = sum(1 for s in shapes if s["sites"])
    notes = []
    fns = {(by_id[i].get("file"), by_id[i].get("symbol")) for i in sids if i in by_id}
    if kind == "fires_together":
        located = bool(members) and len(fns) == 1 and m["shapes_located"] == len(shapes)
        confidence = "code_and_production" if located else "production_only"
        if not located:
            notes.append("source_not_located" if not members else "sites_in_different_functions")
    else:
        confidence = "code_and_production" if members else "production_only"
    if kind == "hot_small" and re.search(WATERMARK, heaviest["text"] or ""):
        notes.append("filter_looks_like_a_watermark")
    first = by_id.get(sids[0]) if sids else None
    return {"fingerprint": _measured_fp(kind, w.engine, sids, tables, shapes), "kind": kind, "label": KIND_LABEL[kind],
            "engine": w.engine or pattern_engine(members), "loops": [], "driver": None,
            "members": members[: cfg["max_members"]], "member_count": len(members), "tables": tables,
            "entry_points": _entry_points(first) if first else [], "code": None, "measured": m,
            "confidence": confidence, "confidence_notes": notes,
            "changes": [{"change": c, "touches": t, "proof": pr} for c, t, pr in CHANGES[kind]],
            "unknowns": list(UNKNOWNS[kind])}


def _measured_fp(kind: str, engine: str, sids: list[str], tables: list[str], shapes: list[dict]) -> str:
    """The fingerprint of a pattern the query log shows. With located call sites: kind, engine and the sorted call-site ids
    (unchanged since the first version). With none (production only, "source not located"), the tables alone are not
    enough: two groups of shapes on the same tables got one fingerprint. Their normalized shape hashes are added, sorted,
    so the fingerprint is the same whatever order the log lists them in and stays the same on a rescan of the same
    shapes. A shape belongs to one pattern only, so two patterns of one run never share it."""
    if sids:
        return _fp(kind, engine, *sorted(sids))
    return _fp(kind, engine, *tables, "shapes", *sorted({str(s["hash"]) for s in shapes}))


def _short_tables(names) -> list[str]:
    return sorted({str(n).rsplit(".", 1)[-1].strip("`\"").lower() for n in names or [] if n})


def _order(p: dict) -> tuple:
    m = p.get("measured") or {}
    code = p.get("code") or {}
    return (-(m.get("read_bytes") or 0), KINDS.index(p["kind"]), 0 if code.get("evidence") == "verified" else 1,
            code.get("hop_min", 99), -(p.get("member_count") or 0), p.get("fingerprint"))
