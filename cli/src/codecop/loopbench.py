"""Loop benchmark: a query run once per item of a loop (N+1, per item) against one batched statement, proven item by item.

A pattern (patterns.py) of kind `n_plus_one` or `per_item`, and the outer item loop of a `fan_out` (one time step at a
time), qualifies by rule only when its loop is traced: the member is reached by calls the code makes (not guessed hops)
and takes the loop's item (`uses_loop_var`). `same_input` (the same statement every turn) stays held back: checked by
hand it was mostly wrong. A lazy ORM load with no call in the code is not in the inventory, so it is not here.

The member must be runnable: a benchmark candidate (rank.json or observed.json) for its call site, whose statement has
an equality on one parameter that takes the item (the key, `k`). The key is found, in this order: the inventory's text
of the call names the loop variable next to that column; the parameter or column is named like the item (or the field
of it the call passes); the only equality parameter left once the ones the driver filters on too, and flags, are put
aside. Anything else is the paid agent step's.

Baseline: the member run N times, once per item, with its other parameters as they are. N comes from the driver for
`n_plus_one` (the driver query's own result on the sandbox data, when the driver is runnable and loaded with the
member; its values are the items when it returns the key's column), else from a setting (`items_typical`), or, with a
production pull, the measured runs per driver run. The heavy run has `heavy_factor` times as many items (at most
`max_items`). The items are values the member's table holds under its other filters, plus items that hold no row
(`absent_share`) and an item listed twice (`duplicate_items`), because a loop sees those too.

Variant, by rule, for the clear single-table case:

  SELECT cols FROM t WHERE k = {p} AND rest              ->  SELECT cols, k AS codecop_k FROM t WHERE k IN (<items>) AND rest
  SELECT count(), sum(x) FROM t WHERE k = {p}            ->  ... , k AS codecop_k ... GROUP BY k  (an item with no row: the
                                                             aggregates over no rows)
  ... GROUP BY g                                          ->  ... GROUP BY g, k
  ... ORDER BY o LIMIT n                                  ->  ClickHouse: ORDER BY o LIMIT n BY k
                                                             PostgreSQL: ROW_NUMBER() OVER (PARTITION BY k ORDER BY o) <= n

`<items>` is written for the developer as a bound list (`IN {codecop_items:Array(T)}`, `= ANY({codecop_items:T[]})`) and run
as literals, in chunks of at most `chunk_size` items. A join, a CTE, a subquery, a window, OFFSET or a key CodeCop cannot
find is the paid agent step's (`prompt`, `estimate`: never run here).

Sameness per item: the batched result, split by `codecop_k`, must give every item the rows its own run returned: an item
with no rows, an item listed twice, and a per-item ORDER BY ... LIMIT under the single-statement tie rule (bench.py:
rows ignoring order; a LIMIT without ORDER BY compares the count; ties compare the rows before the LIMIT and the count;
a baseline that disagrees with itself is not judged). One item with other rows rejects the variant.

What "win" means here (the verdict rule). Round trips fall from N to 1 by construction: that is the change, counted,
not something the sandbox verifies. The reads are measured: summed over the N statements before, over the chunks after
(PostgreSQL: buffer pages). They may fall (N index probes become one range or hash) or rise (an IN list the planner
does not use an index for, a hash over the whole table). Fixed only when every item's rows are reproduced AND the reads
are no worse than the bench's tolerance (bench.WORSE_RATIO) on the typical and the heavy run. Statements fall and reads
rise: a trade-off ("Needs another fix"), never a win on round trips alone.

Results are written to loops.json and joined into patterns.json by fingerprint (`merge`), because patterns.json is
recomputed by every scan and report.
"""

from __future__ import annotations

import copy
import json
import re
import time
import uuid
from datetime import datetime, timezone

import sqlglot
from sqlglot import exp

from . import bench as bench_mod
from . import loopwrites
from .sqlcut import for_prompt
from .engines.base import Measurement, QueryError, SandboxError


def _dialect(engine: str) -> str:
    from .engines import sql_dialect
    return sql_dialect(engine)


FILE = "loops.json"
SCHEMA_VERSION = 1
LOOP_KINDS = ("n_plus_one", "per_item", "fan_out", "per_item_write")     # per_item_write: loopwrites.py
DEFAULTS = {
    "items_typical": 50,            # items per run when neither the driver nor a pull says (per_item)
    "heavy_factor": 10.0,           # the heavy run has this many times the typical run's items
    "max_items": 5000,              # ... and at most this many
    "min_items": 2,                 # a run of fewer items is not a loop worth batching
    "chunk_size": 1000,             # items per batched statement (an IN list longer than this is split)
    "absent_share": 0.1,            # share of the items that hold no row (at least one)
    "duplicate_items": 1,           # items listed twice
    "max_compare_rows": 500_000,    # rows fetched for the per-item comparison, summed over a run; past it: not shown
    "min_items_per_run_measured": 1.5,   # production's runs per driver run at or under this: nothing to batch
    "runs": 1,                      # timed runs of each batched statement (the per-item statements run once each)
    "agent_cost_per_member_usd_low": 0.03,
    "agent_cost_per_member_usd_high": 0.06,
    "agent_max_sql_chars": 60_000,  # a statement longer than this is cut in the prompt, and the prompt says so
    "orm_limit_value": 50,
    "agent_sites_per_call": 12,     # member call sites per agent call of the paid step
    "agent_rounds": 3,              # `codecop scan`: rounds of the loop step, an answer opening the next question (a path then its batch)
    "agent_context_lines": 15,      # lines of code shown around the statement and below the loop
    "agent_max_columns": 60,        # columns of a table shown          # `LIMIT «n»` of an ORM translation is run with this many rows
    "write_items_small": 10,        # write loops (loopwrites.py): items of the smallest, typical and heavy run
    "write_items_typical": 100,
    "write_items_heavy": 500,
    "write_runs": 2,                # timed runs of each side of a write loop; the fastest counts
    "max_bench_seconds": 1800,      # the loop benchmark's sandbox time in a run, at most (0: no bound); members not run by
                                    # then stay "not benchmarked yet" (hottest first, so the coldest are left)
}
BOOL_DEFAULTS = {"fan_out_items": True}     # a fan-out's outer items, batched within one time step
RULES = ("in_list", "in_list_group_by", "in_list_limit_by", "in_list_row_number")
# what a loop pattern ends with: the four states of blockers.py; reasons of its own
REASONS = {
    "fixed": ("batch_verified",),
    "blocked": ("batch_reads_more", "loop_item_not_reproduced", "loop_batch_misses_writes", "loop_body_does_more"),
    "not_judged": ("engine_not_benchmarkable", "other_engine_run", "loop_not_traced", "same_input_held_back",
                   "loop_member_not_runnable", "loop_member_not_a_read", "loop_writes_rows_it_reads", "loop_key_not_found",
                   "loop_variants_not_asked", "sameness_not_shown", "parameters_match_no_rows", "sandbox_table_not_loaded",
                   "sandbox_could_not_run", "bench_not_run", "statement_known_at_run_time", "loop_sized_by_assumption"),
    "nothing_to_gain": ("one_item_per_run", "negligible_gain", "loop_count_small", "loop_in_script_run_by_hand"),
}
NEXT_STEP = {
    "batch_verified": "batch_the_loop",
    "batch_reads_more": "ask_agent_for_loop_variant",
    "loop_item_not_reproduced": "ask_agent_for_loop_variant",
    "engine_not_benchmarkable": "measure_by_hand",
    "other_engine_run": "run_codecop_bench_for_that_engine",
    "loop_not_traced": "ask_agent_to_confirm_loop_path",
    "same_input_held_back": "read_the_loop_by_hand",
    "loop_member_not_runnable": "ask_agent_for_loop_statement",
    "loop_member_not_a_read": "read_the_loop_by_hand",
    "loop_writes_rows_it_reads": "read_the_loop_by_hand",
    "loop_batch_misses_writes": "move_writes_after_batched_read",
    "loop_key_not_found": "ask_agent_for_loop_variant",
    "loop_variants_not_asked": "ask_agent_for_loop_variant",
    "sameness_not_shown": "check_parameters_select_rows",
    "parameters_match_no_rows": "check_parameters_select_rows",
    "sandbox_table_not_loaded": "fix_table_build",
    "sandbox_could_not_run": "read_the_server_error",
    "bench_not_run": "run_codecop_bench",
    "statement_known_at_run_time": "ask_agent_for_loop_statement",
    "one_item_per_run": "none",
    "loop_body_does_more": "read_the_loop_by_hand",
    "negligible_gain": "none",
    "loop_sized_by_assumption": "count_the_loop_items",
    "loop_count_small": "none",
    "loop_in_script_run_by_hand": "none",
}
WORDS = {
    "batch_verified": "Fixed: one batched statement gives every item its own rows and reads no more than the per-item statements",
    "batch_reads_more": "Trade-off: the statements fall to one, but the batched statement reads more than the per-item ones",
    "loop_item_not_reproduced": "Needs another fix: the batched result does not give every item its own rows",
    "engine_not_benchmarkable": "Engine not benchmarkable: its statements run on an engine CodeCop has no sandbox for (MySQL or SQL Server, say)",
    "other_engine_run": "Not judged in this run: its statements run on another engine than this benchmark's; that engine's bench judges it",
    "loop_not_traced": "Not judged: the loop's calls were guessed, or whether the item reaches the query was not traced; the paid "
                       "step can confirm the path (said as the agent's, not as traced)",
    "same_input_held_back": "Evidence only: the same statement every turn; held back, because it is mostly wrong",
    "loop_member_not_a_read": "Not judged: the member reads no table (an advisory lock, pg_notify, set_config): no rows to batch",
    "loop_writes_rows_it_reads": "Not judged: every item's rows were reproduced with the reads alone, but the loop also writes the table it reads; a read batched ahead of the loop may miss what an earlier item wrote",
    "loop_batch_misses_writes": "Needs another fix: every item's rows were reproduced by the batched read, but the loop also writes "
                                "rows of that table another item may read (an insert, or a write not keyed by the item); the writes "
                                "must move after the batched read, or the read stays per item",
    "loop_member_not_runnable": "Not judged: the member has no runnable form by rule (an ORM call not translated, a part known only "
                                "at run time, or a table the repository does not define); the paid step writes it",
    "loop_key_not_found": "Not judged: which parameter takes the item could not be told from the statement",
    "loop_variants_not_asked": "Not judged: no rule batches this statement; the paid agent step was not run",
    "sameness_not_shown": "Not judged: the items' rows could not be compared",
    "parameters_match_no_rows": "Not judged: no item selects a row, so sameness is not shown",
    "sandbox_table_not_loaded": "Not judged: a table of the loop could not be built in the sandbox",
    "sandbox_could_not_run": "Not judged: the sandbox refused a statement of the loop",
    "bench_not_run": "Not judged: the loop was not benchmarked yet",
    "statement_known_at_run_time": "Could not be judged: part of the statement is only known at run time (a parameter with no "
                                   "value and no column to read one from, or a part discover could not read)",
    "one_item_per_run": "Nothing to gain: production runs it about once per driver run",
    "loop_body_does_more": "Needs another fix: every item's rows were reproduced by the batched read, but the loop does more "
                           "than the read (items run concurrently, take locks, run in a transaction of their own, or an item's "
                           "error is handled and the loop goes on): batching changes that, and the read comparison does not measure it",
    "negligible_gain": "Low value fix: the batch saves little for the items the loop sees",
    "loop_sized_by_assumption": "Verified, sized by assumption: one batched statement gives every item its own rows, and how many "
                                "items the loop sees is not known, so the gain is shown per item and at 10, 100 and 1,000 items, "
                                "not judged",
    "loop_count_small": "Low value: the code bounds how many items the loop sees at a few (a literal or constant list, a "
                        "capped read, every loop around it bounded too), so batching saves a few round trips at most "
                        "(loopcount.py; evidence.basis says what shows it)",
    "loop_in_script_run_by_hand": "Low value: the loop runs only in a script started by hand (its statements are reached "
                                  "only from programs, and its file is one's entry), not on a hot path",
}
STATE_WORDS = {"fixed": "Fixed", "blocked": "Needs another fix", "not_judged": "Could not be judged", "nothing_to_gain": "Nothing to gain"}
NOT_TRACED_WHY = ("guessed_call", "named_not_called", "framework_calls_per_row", "loop_variable_not_traced", "driver_guessed", "lazy_load_eager_unknown")
CH_AGGREGATES = re.compile(r"^(?:uniq\w*|any\w*|arg(?:Min|Max)\w*|group\w*|quantile\w*|median\w*|topK\w*|\w+If|\w+State|\w+Merge|"
                           r"sumMap|minMap|maxMap|countDistinct|count|sum\w*|avg\w*|min|max|stddev\w*|var\w*|corr|covar\w*|"
                           r"bitAnd|bitOr|bitXor|histogram|entropy|simpleLinearRegression|first_value|last_value)$", re.I)
NUMERIC = re.compile(r"^(?:U?Int\d*|Float\d*|Decimal.*|int\d?|integer|bigint|smallint|numeric.*|real|double precision|float\d?|"
                     r"serial|bigserial|smallserial|oid)$", re.I)
MARKER = "codecop_items_marker"


def settings_of(config: dict | None) -> dict:
    out = {**DEFAULTS, **BOOL_DEFAULTS}
    for k, v in (config or {}).items():
        if k in DEFAULTS and isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = type(DEFAULTS[k])(v)
        elif k in BOOL_DEFAULTS and isinstance(v, bool):
            out[k] = v
    return out


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- which patterns qualify

def _agent_confirmed(m: dict) -> bool:
    return (m.get("path_confirmed") or {}).get("by") == "agent" and (m.get("path_confirmed") or {}).get("item_reaches") is True


def qualifying_members(p: dict) -> list[dict]:
    """Members reached by resolved calls only that take the loop's item, and members whose path and item the paid
    step confirmed by reading the code (`path_confirmed: {by: agent}`: said apart from traced)."""
    return [m for m in p.get("members") or [] if (m.get("depends_on_loop_var") is True and m.get("verified") is True) or _agent_confirmed(m)]


def qualify(p: dict, cfg: dict | None = None) -> tuple[bool | None, str | None]:
    """(qualifies, why not). None for a kind this benchmark is not about."""
    cfg = cfg or settings_of(None)
    kind = p.get("kind")
    if kind == "same_input":
        return False, "same_input_held_back"
    if kind not in LOOP_KINDS or not p.get("loops"):
        return None, None
    if kind == "fan_out" and not cfg["fan_out_items"]:
        return None, None
    confirmed = any(_agent_confirmed(m) for m in p.get("members") or [])
    if (p.get("driver") or {}).get("verified") is False and kind == "n_plus_one" and not confirmed:
        return False, "loop_not_traced"
    if not (p.get("loops") or [{}])[0].get("verified", True) and not confirmed:
        return False, "loop_not_traced"
    if not qualifying_members(p):
        return False, "loop_not_traced"
    return True, None


# --------------------------------------------------------------------------- the key: which parameter takes the item

PARAM = re.compile(r"\{(\w+)\s*:\s*([^{}]+?)\}")
INV_PLACEHOLDER = re.compile(r"«([^«»]*)»")


def _tokens(name: str) -> set[str]:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(name or ""))
    out = {t for t in re.split(r"[^A-Za-z0-9]+", s.lower()) if t}
    return {t[:-1] if len(t) > 3 and t.endswith("s") else t for t in out} - {"id", "ids", "the", "a", "get", "by", "of"}


def _unquote(col: str) -> str:
    return re.sub(r'[`"]', "", col).rsplit(".", 1)[-1]


RUNTIME_TEXT = "statement_known_at_run_time"      # blockers.RUNTIME_TEXT


def runtime_left(cand: dict, key_param: str | None) -> list[str]:
    """What of a member's statement no run of the loop bench gives a value: not the item (`key_param`), not a parameter
    the candidate carries, not one read from a column of the sandbox's rows (`synthesized`). blockers.unbound_parts."""
    from .blockers import unbound_parts
    bound = set(cand.get("params") or {}) | set(cand.get("synthesized") or {}) | ({key_param} if key_param else set())
    return unbound_parts(cand.get("baseline_sql") or "", bound)


def equalities(sql: str, dialect: str) -> list[dict] | None:
    """Every `<expr> = {param:Type}` of the statement's WHERE and PREWHERE: [{expr, column, param, type}]. None when the
    statement does not parse."""
    from .groupbench import _protect, _unprotect
    from .sqlinfo import conjuncts
    try:
        tree = sqlglot.parse_one(_protect(sql, dialect), read=dialect)
    except Exception:       # a statement the parser does not take
        return None
    if not isinstance(tree, exp.Select):
        return None
    out = []
    for where in (tree.args.get("prewhere"), tree.args.get("where")):
        for c in conjuncts(where):
            if not isinstance(c, exp.EQ):
                continue
            for side, other in ((c.left, c.right), (c.right, c.left)):
                text = _unprotect(other.sql(dialect=dialect))
                m = PARAM.fullmatch(text.strip())
                if not m or side.find(exp.Placeholder) or PARAM.search(_unprotect(side.sql(dialect=dialect))):
                    continue
                col = side.find(exp.Column)
                out.append({"expr": _unprotect(side.sql(dialect=dialect)), "column": col.name if col is not None else "",
                            "param": m.group(1), "type": m.group(2).strip()})
                break
    return out


def _args_of(text: str, start: int) -> list[str]:
    """The arguments of the call whose `(` is at `start`, split at top-level commas."""
    depth, cur, out = 0, [], []
    for ch in text[start:]:
        if ch in "([{":
            depth += 1
            if depth == 1:
                continue
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                out.append("".join(cur).strip())
                return [a for a in out if a]
        if depth == 1 and ch == ",":
            out.append("".join(cur).strip())
            cur = []
        elif depth >= 1:
            cur.append(ch)
    return []


def passed_params(root, loop: dict, member_file: str, symbol: str) -> set[str]:
    """The member function's parameters the loop hands its item to, read from the code: the call to it in the loop's
    body, its keyword arguments and (by the function's own signature) its positional ones that mention the loop's
    variable. Only one hop (the loop calls the member's function itself); empty when it cannot be told."""
    from .patterns import Source
    vars_ = [v for v in loop.get("vars") or [] if v and v != "_"]
    if root is None or not vars_ or int(loop.get("hop") or 0) != 1 or not symbol:
        return set()
    src = Source(root, 400)
    got = src.loop(loop.get("file") or "", int(loop.get("line") or 0))
    if not got:
        return set()
    name = symbol.split(".")[-1]
    named = re.compile(r"\b(?:%s)\b" % "|".join(re.escape(v) for v in vars_))
    sig = None
    lines = src.lines(member_file) or []
    for i, t in enumerate(lines):
        if re.match(r"\s*(?:async\s+)?def\s+%s\s*\(" % re.escape(name), t):
            text = "\n".join(lines[i:i + 30])
            params = _args_of(text, text.index("("))
            sig = [re.split(r"[:=]", p)[0].strip().lstrip("*") for p in params]
            sig = [p for p in sig if p and p not in ("self", "cls", "/", "")]
            break
    out: set[str] = set()
    text = got[2]
    for m in re.finditer(r"\b%s\s*\(" % re.escape(name), text):
        for i, a in enumerate(_args_of(text, m.end() - 1)):
            kw = re.match(r"^(\w+)\s*=(?!=)\s*(.*)$", a, re.S)
            value = kw.group(2) if kw else a
            if not named.search(value):
                continue
            if kw:
                out.add(kw.group(1))
            elif sig is not None and i < len(sig):
                out.add(sig[i])
    return out


def find_key(cand: dict, site: dict | None, loop: dict, driver_sql: str | None, dialect: str, call_text: str = "",
             passed: set[str] | None = None) -> tuple[dict | None, str]:
    """(key, basis): the equality whose parameter takes the loop's item, and how that was told; (None, why) when not."""
    eqs = equalities(cand.get("baseline_sql") or "", dialect)
    if eqs is None:
        return None, "the statement does not parse"
    if not eqs:
        return None, "no equality on a parameter"
    vars_ = [v for v in loop.get("vars") or [] if v and v != "_"]
    text = str((site or {}).get("sql") or "")
    # 0. the statement has one parameter and the loop's item reaches the statement (only such members are planned): it
    # is that parameter
    if len(eqs) == 1 and len({m.group(1) for m in PARAM.finditer(cand.get("baseline_sql") or "")}) == 1:
        return eqs[0], "the statement's only parameter, and the loop's item reaches the statement"
    # 1. the inventory's text names the loop variable in a value next to a column: `name = «dep.name»`
    if vars_ and int(loop.get("hop") or 0) == 0:
        named = re.compile(r"\b(?:%s)\b" % "|".join(re.escape(v) for v in vars_))
        with_var = [m for m in INV_PLACEHOLDER.finditer(text) if named.search(m.group(1))]
        if len(with_var) > 1:
            # the item reaches more than one filter (a composite key, or a filter chosen per item): not one IN list
            return None, "the item reaches more than one filter (a composite key)"
        for m in re.finditer(r"([\w.\"`]+)\s*=\s*«([^«»]*)»", text):
            if named.search(m.group(2)):
                col = _unquote(m.group(1))
                hit = [e for e in eqs if e["column"].lower() == col.lower()]
                if len(hit) == 1:
                    return hit[0], "the call passes the loop's item to this column"
    # 1b. one hop down: the loop hands its item to these parameters of the member's function, and the inventory's text
    # names the parameter next to a column: `user_id = «user_id»`
    if passed:
        cols = {_unquote(m.group(1)).lower() for m in re.finditer(r"([\w.\"`]+)\s*=\s*«([^«»]*)»", text)
                if re.split(r"[.\[(]", m.group(2).strip())[0] in passed}
        hit = [e for e in eqs if e["column"].lower() in cols]
        if len(hit) == 1:
            return hit[0], "the loop passes its item to the parameter this column is compared with"
    # 2. a parameter or column named like the item, or like the field of it the call passes (`c.Author.Email`)
    words = set()
    for v in vars_:
        words |= _tokens(v)
    for v in vars_:
        for m in re.finditer(r"\b%s((?:\.\w+)+)" % re.escape(v), call_text or ""):
            words |= _tokens(m.group(1))
    if words:
        hit = [e for e in eqs if (_tokens(e["param"]) | _tokens(e["column"])) & words]
        if len(hit) == 1:
            return hit[0], "the parameter is named like the loop's item"
    # 3. the one equality left once the driver's own filters and flags are put aside
    driver_cols = {e["column"].lower() for e in (equalities(driver_sql, dialect) or [])} if driver_sql else set()
    params = cand.get("params") or {}

    def flag(e: dict) -> bool:
        v = params.get(e["param"])
        return isinstance(v, bool) or str(v).lower() in ("true", "false") or re.match(r"^(?:Bool|boolean)$", e["type"], re.I) is not None
    left = [e for e in eqs if e["column"].lower() not in driver_cols and not flag(e)]
    if len(left) == 1:
        return left[0], "the only equality on a parameter the driver does not filter on"
    return None, f"{len(left) or len(eqs)} equalities could take the item"


# --------------------------------------------------------------------------- the batched statement, by rule

def _is_aggregate(node, dialect: str) -> bool:
    if node.find(exp.AggFunc):
        return True
    return dialect == "clickhouse" and any(CH_AGGREGATES.match(f.name or "") for f in node.find_all(exp.Anonymous))


def batched(sql: str, key: dict, dialect: str) -> tuple[dict | None, str]:
    """The batched form of a per-item statement: (variant, "") or (None, why no rule applies).

    The variant: {rule, marker_sql, marker_unlimited, sql (with the bound list), per_item: {order_by, limit, absent}}."""
    from .groupbench import _protect, _unprotect
    from .sqlinfo import conjuncts
    try:
        tree = sqlglot.parse_one(_protect(sql, dialect), read=dialect)
    except Exception:
        return None, "the statement does not parse"
    if not isinstance(tree, exp.Select):
        return None, "not a single SELECT (a set operation)"
    if tree.args.get("with_") or tree.args.get("with"):
        return None, "reads a CTE"
    if tree.args.get("joins"):
        return None, "joins tables"
    src = tree.args.get("from_") or tree.args.get("from")
    base = src.this.this if src is not None and isinstance(src.this, exp.Final) else (src.this if src is not None else None)
    if not isinstance(base, exp.Table):
        return None, "reads a subquery"
    if any(s is not tree for s in tree.find_all(exp.Select)) or tree.find(exp.Subquery):
        return None, "holds a subquery"
    if tree.find(exp.Window):
        return None, "holds a window function"
    if tree.args.get("offset") is not None:
        return None, "pages with OFFSET"
    limit = tree.args.get("limit")
    if limit is not None and limit.args.get("expressions"):
        return None, "already LIMIT n BY"
    target = None
    for where in (tree.args.get("prewhere"), tree.args.get("where")):
        for c in conjuncts(where):
            if isinstance(c, exp.EQ) and any(PARAM.fullmatch(_unprotect(s.sql(dialect=dialect)).strip() or "") and
                                             PARAM.fullmatch(_unprotect(s.sql(dialect=dialect)).strip()).group(1) == key["param"]
                                             for s in (c.left, c.right)):
                target = c
    if target is None:
        return None, "the key's equality is not a top-level filter"
    side = target.left if _unprotect(target.right.sql(dialect=dialect)).strip().startswith("{") else target.right
    if PARAM.search(_unprotect(side.sql(dialect=dialect))):
        return None, "the key's other side holds a parameter"
    if len(re.findall(r"\{%s\s*:" % re.escape(key["param"]), sql)) > 1:
        return None, "the key's parameter is used twice"
    kexpr = side.copy()
    nothing = sqlglot.parse_one("1 = 0", read=dialect)
    target.replace(nothing)
    # what the member returns for an item no row holds, written without any item: for an aggregate, its value over no rows
    empty_sql = _unprotect(tree.sql(dialect=dialect))
    nothing.replace(exp.In(this=side.copy(), expressions=[exp.column(MARKER)]))
    aggregate = bool(tree.args.get("group")) or any(_is_aggregate(e, dialect) for e in tree.expressions)
    group = tree.args.get("group")
    if group is not None and (group.args.get("grouping_sets") or group.args.get("rollup") or group.args.get("cube") or group.args.get("totals")):
        return None, "GROUPING SETS, ROLLUP or CUBE"
    tree.set("expressions", list(tree.expressions) + [exp.alias_(kexpr.copy(), "codecop_k")])
    absent = "no_rows"
    if aggregate:
        if group is None:
            tree.set("group", exp.Group(expressions=[kexpr.copy()]))
            absent = "aggregate_over_no_rows"
        else:
            group.set("expressions", list(group.expressions) + [kexpr.copy()])
    order = tree.args.get("order")
    aliases = {e.alias: e.this for e in tree.expressions if isinstance(e, exp.Alias)}

    def resolved(o):
        o = o.copy()
        for c in list(o.find_all(exp.Column)):
            if not c.table and c.name in aliases and not (isinstance(aliases[c.name], exp.Column) and aliases[c.name].name == c.name):
                if c is o:
                    return aliases[c.name].copy()
                c.replace(aliases[c.name].copy())
        return o
    order_text = ", ".join(_unprotect(o.sql(dialect=dialect)) for o in order.expressions) if order is not None else ""
    limit_text = _unprotect(limit.args["expression"].sql(dialect=dialect)) if limit is not None and limit.args.get("expression") is not None else ""
    if limit is not None and not limit_text:
        return None, "a LIMIT CodeCop does not read"
    unlimited = tree.copy()
    unlimited.set("order", None)
    unlimited.set("limit", None)
    if limit is None:
        tree.set("order", None)
        rule = "in_list_group_by" if aggregate else "in_list"
        main = tree
    elif dialect == "clickhouse":
        tree.set("limit", exp.Limit(expression=limit.args["expression"].copy(), expressions=[kexpr.copy()]))
        rule = "in_list_limit_by"
        main = tree
    else:
        inner = tree.copy()
        inner.set("order", None)
        inner.set("limit", None)
        over = f"ROW_NUMBER() OVER (PARTITION BY {kexpr.sql(dialect=dialect)}" + (
            " ORDER BY " + ", ".join(resolved(o).sql(dialect=dialect) for o in order.expressions) if order is not None else "") + ")"
        inner.set("expressions", list(inner.expressions) + [exp.alias_(sqlglot.parse_one(over, read=dialect), "codecop_rn")])
        main = sqlglot.parse_one(f"SELECT * FROM ({inner.sql(dialect=dialect)}) AS codecop_b WHERE codecop_rn <= {limit.args['expression'].sql(dialect=dialect)}",
                                 read=dialect)
        rule = "in_list_row_number"
    marker_sql = _unprotect(main.sql(dialect=dialect))
    marker_unlimited = _unprotect(unlimited.sql(dialect=dialect))
    typ = key["type"]
    # the list as the developer binds it: an array parameter, or on SQLite (no arrays) one JSON text parameter
    bound = (f"IN {{codecop_items:Array({typ})}}" if dialect == "clickhouse" else
             "IN (SELECT value FROM json_each({codecop_items:TEXT}))" if dialect == "sqlite" else f"= ANY({{codecop_items:{typ}[]}})")
    return {"rule": rule, "marker_sql": marker_sql, "marker_unlimited": marker_unlimited,
            "sql": marker_sql.replace(f"IN ({MARKER})", bound), "key_expr": _unprotect(kexpr.sql(dialect=dialect)),
            **({"empty_sql": empty_sql} if absent == "aggregate_over_no_rows" else {}),
            "per_item": {"order_by": order_text, "limit": limit_text, "absent": absent,
                         "split": "codecop_k" + (", codecop_rn" if rule == "in_list_row_number" else "")}}, ""


def literal(v, typ: str, dialect: str) -> str:
    if v is None:
        return "NULL"
    t = re.sub(r"^(?:Nullable|LowCardinality)\((.*)\)$", r"\1", str(typ or "").strip())
    t = re.sub(r"^(?:Nullable|LowCardinality)\((.*)\)$", r"\1", t)
    s = str(v).lower() if isinstance(v, bool) else str(v)
    if NUMERIC.match(t) and re.fullmatch(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", s):
        return s
    if dialect == "clickhouse":
        return "'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'"
    return "'" + s.replace("'", "''") + "'"


def with_items(marker_sql: str, items: list, typ: str, dialect: str) -> str:
    return marker_sql.replace(f"IN ({MARKER})", "IN (" + ", ".join(literal(v, typ, dialect) for v in items) + ")")


# --------------------------------------------------------------------------- plans

def _site_maps(rank: dict | None, observed: dict | None) -> tuple[dict, dict]:
    by_site, by_place = {}, {}
    for c in (rank or {}).get("candidates") or []:
        if c.get("sql_from") != "query_log" and c.get("id") and c.get("baseline_sql"):
            by_site.setdefault(str(c["id"]), c)
    for c in (observed or {}).get("candidates") or (rank or {}).get("candidates") or []:
        o = c.get("observed") or {}
        if c.get("sql_from") == "query_log" and c.get("baseline_sql"):
            for sid in o.get("places") or []:
                by_place.setdefault(str(sid), c)
    return by_site, by_place


def _call_text(root, member: dict) -> str:
    from .patterns import Source
    src = Source(root, 3)
    lines = src.lines(member.get("file") or "") or []
    i = int(member.get("line") or 0)
    return "\n".join(lines[max(i - 1, 0): i + 1]) if lines else ""


PLACEHOLDER = re.compile(r"[$?](\d+)|\?(?![?|&])")      # $1, SQLite's ?1, ?
COMPARE_LEFT = re.compile(r"(\"?[A-Za-z_][\w]*\"?(?:\.\"?[A-Za-z_][\w]*\"?)?)\s*(?:=|<>|!=|<=|>=|<|>|\bLIKE\b|\bILIKE\b)\s*$", re.I)
TABLE_ALIAS = re.compile(r"\b(?:FROM|JOIN)\s+([`\"\w.]+)(?:\s+(?:AS\s+)?(?!(?:WHERE|JOIN|LEFT|RIGHT|INNER|OUTER|CROSS|ON|USING|GROUP|ORDER|LIMIT|UNION|NATURAL)\b)(\w+))?", re.I)
COMPARE_RIGHT = re.compile(r"^\s*(?:=|<>|!=|<=|>=|<|>)\s*(\"?[A-Za-z_][\w]*\"?(?:\.\"?[A-Za-z_][\w]*\"?)?)", re.I)
CAST_AFTER = re.compile(r"^::\s*([A-Za-z_][\w ]*?)(?=[\s),;]|$)")


PG_RESERVED = frozenset("""all analyse analyze and any array as asc asymmetric both case cast check collate column constraint create
current_catalog current_date current_role current_time current_timestamp current_user default deferrable desc distinct do else end
except false fetch for foreign from grant group having in initially intersect into lateral leading limit localtime localtimestamp
not null offset on only or order placing primary references returning select session_user some symmetric table then to trailing
true union unique user using variadic when where window with authorization binary collation concurrently cross freeze full ilike
inner is isnull join left like natural notnull outer overlaps right similar tablesample verbose""".split())
VALUE_SLOT = re.compile(r"(?:=|<>|!=|<=|>=|<|>|\bLIKE|\bILIKE)\s*$", re.I)
# A translated string comparison can put a constant prefix before the bound operand.
LIKE_PREFIX = re.compile(r"\bI?LIKE\s+'(?:[^']|'')*'\s*\|\|\s*$", re.I)
LIMIT_SLOT = re.compile(r"\b(LIMIT|OFFSET)\s*$", re.I)
# an item of an IN list or of a VALUES row, the array of ANY / ALL, a bound of BETWEEN
LIST_SLOT = re.compile(r"(?:\b(?:IN|ANY|ALL)\s*\(|\bVALUES\s*(?:\((?:[^()]|\([^()]*\))*\)\s*,\s*)*\()(?:[^()]|\([^()]*\))*$|"
                       r"\bBETWEEN\s*$|\bBETWEEN\s+\S+\s+AND\s*$", re.I)
# builders that send every value as a bound parameter: a «…» where a value stands is one, whatever expression made it
BOUND_VALUE_LIBS = {"drizzle", "prisma", "supabase"}
# a list bound whole (`lists`): an ORM's `IN («ids»)` (ActiveRecord where(id: ids), Django __in, SQLAlchemy in_(),
# Prisma in) and a named value alone in an IN list, `IN (:ids)` (JPA, Spring, SQLAlchemy's expanding bindparam), are
# written bare (`IN «ids»`, `IN :ids`) so typedparams.bind types them as an array; a bare `IN` before a slot is one
ORM_IN_LIST = re.compile(r"\b((?:NOT\s+)?IN)\s*\(\s*(«[^«»]*»)\s*\)", re.I)
Q_IN_LIST = re.compile(r"\b((?:NOT\s+)?IN)\s*\(\s*(\?)\s*\)", re.I)
NAMED_IN_LIST = re.compile(r"\b((?:NOT\s+)?IN)\s*\(\s*(:[A-Za-z_]\w*)\s*\)", re.I)
BARE_IN_SLOT = re.compile(r"\bIN\s*$", re.I)
NAMED_PARAM = re.compile(r"%\((\w+)\)s|%s|(?<![:\w]):([A-Za-z_]\w*)")


def _outside_quotes(sql: str):
    """(start, end) spans of `sql` outside string literals, quoted identifiers and comments."""
    i, n, start = 0, len(sql), 0
    while i < n:
        ch = sql[i]
        if ch in "'\"":
            yield start, i
            j = i + 1
            while j < n:
                if sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch:
                        j += 2
                        continue
                    break
                j += 1
            i = start = j + 1
            continue
        if sql.startswith("--", i):
            yield start, i
            j = sql.find("\n", i)
            i = start = n if j < 0 else j
            continue
        i += 1
    yield start, n


def member_text(site: dict | None, engine: str, limit_value: int = 50, lists: bool = False) -> tuple[str | None, list[str], str]:
    """The member's statement as the sandbox runs it, with its parameters as `$n`: (sql, notes, why_not).

    literal / constant  the code's own text; driver placeholders `%s`, `%(name)s` (psycopg) and `:name` (SQLAlchemy
                        text()) become `$n`
    orm / template      discover's translation of the ORM call (SQLAlchemy select / session.get / Query, Django
                        QuerySets, Prisma, ent, ...): each value it marks `«expr»` beside a comparison becomes `$n`;
                        `LIMIT «n»` takes the setting `orm_limit_value`; a table name PostgreSQL reserves (`user`) is
                        quoted. Any other `«…»` is a part of the statement only known at run time (a filter built by
                        a function, an optional clause, a table chosen per call): not runnable by rule.
    """
    if not site:
        return None, [], "no call site"
    sql = site.get("sql") or ""
    res = site.get("resolution")
    if not sql.strip():
        return None, [], ("the ORM call was not translated to SQL" if res == "orm" else "the statement is not known as text")
    if res not in ("literal", "constant", "orm", "template"):
        return None, [], "the statement is not fixed text in the code"
    notes: list[str] = []
    if lists and engine in ("postgres", "clickhouse"):
        # `lists`: an IN list's one value bound as the whole list (ORM_IN_LIST); SQLite has no array to bind it as
        if res == "orm" or site.get("orm_lists"):
            sql = ORM_IN_LIST.sub(r"\1 \2", sql)
        if site.get("orm_lists"):
            sql = Q_IN_LIST.sub(r"\1 \2", sql)        # a variant of an ORM call's family: its list slot written `IN (?)`
        sql = NAMED_IN_LIST.sub(r"\1 \2", sql)
    if "«" in sql:
        out, last, n = [], 0, len(re.findall(r"\$(\d+)", sql))
        bound = ((site.get("orm") or {}).get("library") or "") in BOUND_VALUE_LIBS
        for m in re.finditer(r"«([^«»]*)»", sql):
            before = sql[last:m.start()]
            inner = m.group(1).strip()
            slot = bool(VALUE_SLOT.search(before)) or (bound and bool(LIST_SLOT.search(("".join(out[-40:]) + before)[-1500:])))
            listed = lists and bool(BARE_IN_SLOT.search(before))
            slot = slot or listed or (res == "orm" and bool(LIKE_PREFIX.search(before)))
            # a value: a name, a field, an item of a mapping, or one call on such a value (`str(row.id)`)
            plain = re.fullmatch(r"(?:[\w.]+\()*[\w.]+(?:\[[\w.'\"]+\])*(?:\.\w+)*\)*", inner) and inner.count("(") == inner.count(")")
            # an ORM's list: one expression that makes it (`keys.map(&:last)`, `ids`), never words describing it
            plain = plain or (listed and re.fullmatch(r"[^\s«»]+", inner) and inner.count("(") == inner.count(")"))
            if not plain and not (bound and (slot or LIMIT_SLOT.search(before)) and not inner.startswith(("optional:", "columns of ", "..."))):
                return None, [], f"a part of the statement is only known at run time: «{inner[:60]}»"
            if slot:
                n += 1
                out.append(before + f"${n}")
            elif LIMIT_SLOT.search(before):
                out.append(before + str(int(limit_value)))
                notes.append(f"{LIMIT_SLOT.search(before).group(1).upper()} «{inner[:40]}» run as {int(limit_value)} (setting orm_limit_value)")
            else:
                return None, [], f"a part of the statement is only known at run time: «{inner[:60]}»"
            last = m.end()
        out.append(sql[last:])
        sql = "".join(out)
        if res in ("orm", "template"):
            notes.append("the ORM call's SQL as CodeCop translated it; every value it passes is a parameter")
    if "«" in sql or "»" in sql:
        return None, [], "a part of the statement is only known at run time"
    if not re.search(r"\$\d+|\?(?![?|&])", sql):
        # driver placeholders, outside quotes: %s / %(name)s (psycopg), :name (SQLAlchemy text)
        out, n, names, prev = [], 0, {}, 0
        for a, b in _outside_quotes(sql):
            out.append(sql[prev:a])         # the quoted part before this span, as it is
            part = sql[a:b]
            pos = 0
            for m in NAMED_PARAM.finditer(part):
                key = m.group(1) or m.group(2)
                if key and key in names:
                    num = names[key]
                else:
                    n += 1
                    num = n
                    if key:
                        names[key] = num
                out.append(part[pos:m.start()] + f"${num}")
                pos = m.end()
            out.append(part[pos:])
            prev = b
        out.append(sql[prev:])
        if n:
            sql = "".join(out)
            notes.append("the driver's placeholders (%s, %(name)s, :name) read as $n")
    if engine == "postgres" and res in ("orm", "template"):
        for t in site.get("tables") or []:
            bare = t.split(".")[-1]
            if bare.lower() in PG_RESERVED or bare != bare.lower():
                if not re.fullmatch(r"\w+", bare):
                    continue
                sql = re.sub(r'(?<!["\w.])%s(?=\s*\.)' % re.escape(bare), f'"{bare}"', sql)
                sql = re.sub(r'(\b(?:FROM|JOIN|UPDATE|INTO)\s+)%s\b(?!")' % re.escape(bare), rf'\1"{bare}"', sql, flags=re.I)
    return sql, notes, ""


def synthesize(site: dict | None, definitions: dict[str, dict], engine: str, inventory: dict | None = None) -> tuple[dict | None, str]:
    """A runnable candidate made from a loop member's own SQL, by rule, when no ranked candidate stands for it: the
    statement is fixed text in the code (literal or constant), every table it reads is loaded in the sandbox, and every
    placeholder (`$1`, `?`) compares a column the definition gives a type to. Its placeholders become `{pN:type}`; the
    values of the ones that do not take the loop's item are read from the sandbox's rows when it runs (run_plan). A
    column it reads that the loaded definition lacks is added to that definition from the repository's schema
    (inventory `tables`, as definitions.complete does), so the sandbox builds it. (None, why not) otherwise."""
    from .rank import _columns
    if not site or site.get("statement") != "select":
        return None, "not a read" if site else "no call site"
    sql, text_notes, why_text = member_text(site, engine, int(DEFAULTS["orm_limit_value"]))
    if sql is None:
        return None, why_text
    if not PLACEHOLDER.search(sql):
        return None, "the statement takes no parameter"
    tables = [t.split(".")[-1].lower() for t in site.get("tables") or []]
    if not tables:
        return None, "it reads no table (a server call such as pg_notify, not a read)"
    if any(t not in definitions for t in tables):
        return None, "a table it reads is not loaded in the sandbox"
    types: dict[str, set[tuple[str, str]]] = {}
    for t in tables:
        got = _columns(definitions[t].get("create_sql") or "", definitions[t]["name"])
        for col, text in (got[1] if got else {}).items():
            words = text.split()
            typ = words[1] if len(words) > 1 else ""
            if engine == "postgres" and len(words) > 2 and words[2].lower() in ("precision", "varying"):
                typ += " " + words[2]
            types.setdefault(col.lower(), set()).add((t, typ.rstrip(",")))
    aliases = {t: t for t in tables}
    for a in TABLE_ALIAS.finditer(sql):
        t = a.group(1).replace('"', "").replace("`", "").split(".")[-1].lower()
        if t in tables:
            aliases[(a.group(2) or t).lower()] = t
    out, params, n, last = [], {}, 0, 0
    for m in PLACEHOLDER.finditer(sql):
        n += 1
        index = int(m.group(1)) if m.group(1) else n
        cast = CAST_AFTER.match(sql[m.end():]) if engine == "postgres" else None
        end = m.end() + (cast.end() if cast else 0)
        left, right = COMPARE_LEFT.search(sql[:m.start()]), COMPARE_RIGHT.match(sql[end:])
        named = ((left or right).group(1) if (left or right) else "").replace('"', "")
        col = named.split(".")[-1].lower()
        found = types.get(col) or set()
        if len(found) > 1 and "." in named:
            # `s.id = ?` with id in two of the tables: the qualifier names the table (its alias, or the table itself)
            qual = named.split(".")[-2].lower()
            found = {f for f in found if aliases.get(qual) == f[0]}
        if len(found) != 1:
            return None, f"placeholder {m.group(0)} does not compare one column of a loaded table"
        table, typ = next(iter(found))
        if engine == "postgres":
            # a column's declared pseudo-type is not a type a value is cast to
            typ = {"serial": "integer", "serial4": "integer", "bigserial": "bigint", "serial8": "bigint", "smallserial": "smallint"}.get(typ.lower(), typ)
        if not typ or "(" in typ and engine == "clickhouse":
            return None, f"the type of {table}.{col} is not known"
        name = f"p{index}"
        params[name] = {"table": definitions[table]["name"], "column": col}
        # `$1::text`: the code's own cast is the parameter's type
        out.append(sql[last:m.start()] + "{" + f"{name}:{cast.group(1).strip() if cast else typ}" + "}")
        last = end
    out.append(sql[last:])
    from .definitions import columns_read
    got = columns_read("".join(out), engine)
    if got is None:
        return None, "the statement does not parse"
    read = {(t, c.lower()) for t, cols in got[0].items() for c in cols} | {(t, c.lower()) for ts, cols in got[1].items() for t in ts for c in cols}
    have = {(t, c) for c, found in types.items() for t, _typ in found}
    lacking = sorted((t, c) for t, c in read if t in tables and (t, c) not in have and not any((o, c) in have for o in tables))
    if lacking:
        from .definitions import _add_columns, _pg_type, _quote, _schema_tables
        schema = _schema_tables(inventory)
        adds: dict[str, list[str]] = {}
        for t, c in lacking:
            col = next((x for x in (schema.get(t) or {}).get("columns") or [] if x.get("name", "").lower() == c), None)
            if col is None or definitions[t].get("source") == "real catalog":
                return None, f"it reads {t}.{c}, which neither the loaded definition nor the repository's schema has"
            adds.setdefault(t, []).append(f"{_quote(col['name'], engine)} {_pg_type(col.get('type') or '') if engine == 'postgres' else col.get('type') or ('TEXT' if engine == 'sqlite' else 'String')}")
        for t, cols in adds.items():
            d = definitions[t]
            d["create_sql"] = _add_columns(d["create_sql"], d["name"], cols)
            d["basis"] = (d.get("basis", "") + f" Completed: {len(cols)} column(s) a loop member reads, from the repository's schema.").strip()
    return {"finding": f"LM-{site.get('id')}", "id": site.get("id"), "tables": [definitions[t]["name"] for t in tables],
            "baseline_sql": "".join(out), "params": {}, "variants": [], "synthesized": params,
            "site": {"file": site.get("file"), "line": site.get("line")},
            **({"assumptions": text_notes} if text_notes else {}),
            **({"orm": site.get("orm")} if site.get("resolution") == "orm" and site.get("orm") else {})}, ""


def prepare(patterns_doc: dict, rank: dict | None, inventory: dict | None, settings: dict | None = None, root=None) -> list[dict]:
    """One plan per qualifying member of every qualifying pattern: its candidate, its key, the batched variant, where
    N comes from. Members that cannot run, or that no rule batches, are plans with `skip` (and `why`)."""
    cfg = settings_of(settings)
    by_site, by_place = _site_maps(rank, rank)
    sites = {s.get("id"): s for s in (inventory or {}).get("call_sites") or []}
    # a write whose statement another call site also sends has no candidate of its own (writes.py keeps one per statement)
    by_hash = {sites[i].get("sql_hash"): c for i, c in by_site.items() if i in sites and sites[i].get("sql_hash")}
    engine = (rank or {}).get("engine") or "clickhouse"
    loaded = {d["name"].split(".")[-1].lower(): d for d in (rank or {}).get("table_definitions") or []}
    plans = []
    for p in patterns_doc.get("patterns") or []:
        ok, _ = qualify(p, cfg)
        if not ok:
            continue
        lp = p["loops"][0]
        drv_ids = (p.get("driver") or {}).get("site_ids") or []
        dcand = next((by_site.get(i) or by_place.get(i) for i in drv_ids if by_site.get(i) or by_place.get(i)), None)
        dsite = sites.get(drv_ids[0]) if drv_ids else None
        for i, m in enumerate(qualifying_members(p)):
            if p["kind"] == loopwrites.KIND:
                wcand = by_site.get(m["site_id"]) or by_hash.get((sites.get(m["site_id"]) or {}).get("sql_hash"))
                plans.append(loopwrites.prepare(p, m, i, wcand, sites.get(m["site_id"]), engine, root, inventory))
                continue
            plan = {"id": f"{p['id']}.{i + 1}", "pattern": p["id"], "fingerprint": p["fingerprint"], "kind": p["kind"],
                    "site_id": m["site_id"], "file": m.get("file"), "line": m.get("line"), "symbol": m.get("symbol"),
                    "tables": m.get("tables") or [], "engine": engine,
                    "measured_per_driver_run": (p.get("measured") or {}).get("executions_per_driver_run"),
                    "measured_driver_rows": (p.get("measured") or {}).get("driver_rows_per_run")}
            cand = by_site.get(m["site_id"]) or by_place.get(m["site_id"])
            if engine == "mongodb":     # a command as JSON, not SQL: its key, batched form and run are loopmongo's
                from . import loopmongo
                plans.append(loopmongo.prepare_read(plan, p, m, cand, sites.get(m["site_id"]), lp, root, inventory))
                continue
            # no candidate of this benchmark's engine: a member on another engine is that engine's to judge, one on an
            # engine CodeCop has no sandbox for (MySQL, say) is never runnable, whatever else is known of it
            why_engine = engine_reason(m.get("engine") or (sites.get(m["site_id"]) or {}).get("engine") or "", engine) if cand is None else None
            if why_engine:
                plan["skip"], plan["member_engine"] = why_engine, m.get("engine") or (sites.get(m["site_id"]) or {}).get("engine")
                plans.append(plan)
                continue
            if cand is None and (sites.get(m["site_id"]) or {}).get("engine") in (engine, ""):
                # no ranked candidate: the member's own fixed SQL on loaded tables is runnable by rule (synthesize)
                cand, why_not = synthesize(sites.get(m["site_id"]), loaded, engine, inventory)
                if cand is not None:
                    plan["synthesized"] = True
                else:
                    # the members step (members.py) says why from the pulled catalog when it tried this member
                    plan["why"] = ((rank or {}).get("members_why") or {}).get(str(m["site_id"])) or why_not
            if cand is None:
                if not [t for t in (sites.get(m["site_id"]) or {}).get("tables") or m.get("tables") or [] if t]:
                    # a server call (an advisory lock, pg_notify, set_config): no table rows to batch
                    plan["skip"] = "loop_member_not_a_read"
                else:
                    plan["skip"] = "loop_member_not_runnable"
                    plan["next_step"] = "ask_agent_for_loop_statement"
                plans.append(plan)
                continue
            dialect = _dialect(engine)
            mlp = next((x for x in (sites.get(m["site_id"]) or {}).get("loop_context") or [] if
                        (x.get("file"), int(x.get("line") or 0)) == (lp.get("file"), int(lp.get("line") or 0))), {**lp, "hop": m.get("hop", 0)})
            if cand.get("agent_key"):
                hit = [e for e in equalities(cand.get("baseline_sql") or "", dialect) or [] if e["param"] == cand["agent_key"]]
                key, basis = (hit[0], "the agent named the parameter that takes the item") if len(hit) == 1 else \
                    (None, "the agent's key parameter is not one equality of its statement")
            else:
                passed = passed_params(root, mlp, m.get("file") or "", str((m.get("path") or [m.get("symbol") or ""])[0])) if root else set()
                key, basis = find_key(cand, sites.get(m["site_id"]), mlp, (dcand or {}).get("baseline_sql") or (dsite or {}).get("sql"),
                                      dialect, _call_text(root, m) if root else "", passed)
            plan.update(finding=cand["finding"], cand=cand, driver=dcand, key_basis=basis)
            if cand.get("sql_from") == "agent":
                plan["sql_from"] = "agent"
            if _agent_confirmed(m) and m.get("verified") is not True:
                plan["path_confirmed"] = "agent"
            if key is None:
                # the paid step named the parameter that takes the item for this statement: used when it is one equality
                said = {str(v.get("param")).strip("{}").split(":")[0] for v in p.get("agent_batch_variants") or []
                        if v.get("site_id") == m["site_id"] and v.get("param")}
                cols = {mm.group(1).split(".")[-1].strip('"').lower() for v in p.get("agent_batch_variants") or [] if v.get("site_id") == m["site_id"]
                        for mm in re.finditer(r"([\w.\"]+)\s+AS\s+codecop_k\b", v.get("sql") or "", re.I)}
                eqs_ = equalities(cand.get("baseline_sql") or "", dialect) or []
                hit = [e for e in eqs_ if e["param"] in said] or [e for e in eqs_ if e["column"].lower() in cols]
                if len(hit) == 1:
                    key, basis = hit[0], "the agent named the parameter that takes the item"
                    plan["key_basis"] = basis
            if key is None:
                plan["skip"] = "loop_key_not_found"
                plans.append(plan)
                continue
            plan["key"] = key
            left = runtime_left(cand, key["param"])
            if left:
                # a placeholder no value is known for (nor the item, nor a column to read one from) or a part discover could
                # not read: classed here, before any sandbox run, not sent and counted as the server's syntax error
                from .blockers import runtime_detail
                plan["skip"], plan["why"] = RUNTIME_TEXT, runtime_detail(left)
                plans.append(plan)
                continue
            variant, why = batched(cand["baseline_sql"], key, dialect)
            agent = [v for v in p.get("agent_batch_variants") or [] if v.get("site_id") == m["site_id"] and v.get("sql")]
            plan["variants"] = ([variant] if variant else []) + [
                {**v, "rule": "agent", "source": "agent", **({"empty_sql": variant["empty_sql"]} if variant and variant.get("empty_sql") else {})}
                for v in agent]
            if variant:
                variant["source"] = "mechanical"
            else:
                plan["no_rule"] = why
            if not plan["variants"]:
                plan["skip"] = "loop_variants_not_asked"
            plans.append(plan)
    return plans


# --------------------------------------------------------------------------- running many statements at once

def _sum(ms: list[Measurement]) -> Measurement:
    from .groupbench import total
    return total(ms) if ms else Measurement(ok=True)


def measure_many(sb, sql: str, plist: list[dict]) -> Measurement:
    """One statement run once per parameter set, its reads summed. ClickHouse: from the query log in one read; PostgreSQL:
    EXPLAIN (ANALYZE, BUFFERS) in one psql session per batch; elsewhere: the sandbox's own measure, once each."""
    eng = getattr(sb, "engine", "")
    if hasattr(sb, "measure_many"):
        return sb.measure_many(sql, plist)          # SQLite: the C counters of one run each, no warm-up
    if eng == "clickhouse" and hasattr(sb, "_http"):
        tag = uuid.uuid4().hex[:12]
        text = sb.frozen(sql.strip().rstrip(";"))
        m = Measurement(ok=False)
        try:
            for i, p in enumerate(plist):
                sb._http(text + " FORMAT Null", p, {"query_id": f"codecop-l-{tag}-{i}", "log_queries": 1, "use_query_cache": 0,
                                                     **getattr(sb, "query_limits", {})})
            sb._http("SYSTEM FLUSH LOGS")
            r = (sb.rows("SELECT count() AS n, sum(read_rows) AS rr, sum(read_bytes) AS rb, sum(result_rows) AS res, max(memory_usage) AS mem, "
                         "sum(query_duration_ms) AS ms, sum(ProfileEvents['SelectedParts']) AS parts, sum(ProfileEvents['SelectedMarks']) AS marks "
                         "FROM system.query_log WHERE type = 'QueryFinish' AND query_id LIKE {p:String}", {"p": f"codecop-l-{tag}-%"}) or [{}])[0]
            if int(r.get("n") or 0) != len(plist):
                m.error = f"{r.get('n')} of {len(plist)} statements in system.query_log"
                return m
            m.read_rows, m.read_bytes, m.result_rows = int(r["rr"]), int(r["rb"]), int(r["res"])
            m.memory_bytes, m.duration_ms = int(r["mem"]), float(r["ms"])
            m.selected_parts, m.selected_marks = int(r["parts"]), int(r["marks"])
            m.ok = True
        except QueryError as e:
            m.error = str(e)
        return m
    if eng == "postgres" and hasattr(sb, "_psql"):
        from .engines.postgres import MARK, render_params, walk_plan, _total
        m = Measurement(ok=True)
        try:
            for start in range(0, len(plist), 200):
                part = plist[start:start + 200]
                script = sb.SESSION + "".join(f"\\echo {MARK}\nEXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) "
                                              f"{sb.frozen(render_params(sql.strip().rstrip(';'), p))};\n" for p in part)
                for chunk in [c.strip() for c in sb._psql(script).split(MARK)[1:] if c.strip()]:
                    plan = json.loads(chunk)[0]
                    root, scans, extra = plan["Plan"], [], {}
                    walk_plan(root, scans, extra)
                    m.read_rows += sum(s["rows"] for s in scans)
                    m.read_bytes += (int(root.get("Shared Hit Blocks") or 0) + int(root.get("Shared Read Blocks") or 0)) * getattr(sb, "block_size", 8192)
                    m.result_rows += int(round(_total(root, "Actual Rows")))
                    m.memory_bytes = max(m.memory_bytes, int(extra.get("memory_kb", 0)) * 1024)
                    m.duration_ms += float(plan.get("Execution Time") or 0)
        except QueryError as e:
            m.ok, m.error = False, str(e)
        except (ValueError, KeyError, IndexError) as e:
            m.ok, m.error = False, f"could not read the EXPLAIN output: {e}"
        return m
    return _sum([sb.measure(sql, p, 1) for p in plist])


def rows_many(sb, sql: str, plist: list[dict]) -> list[list[dict]]:
    """The rows of one statement for each parameter set (PostgreSQL: one psql session per batch)."""
    if getattr(sb, "engine", "") == "postgres" and hasattr(sb, "_psql"):
        from .engines.postgres import MARK, render_params
        out = []
        for start in range(0, len(plist), 200):
            part = plist[start:start + 200]
            # the measuring session's extra_float_digits = 0 would print a float otherwise than sb.rows does (the batched
            # rows and a second run): every row with a float then looked unrepeatable
            script = sb.SESSION + "SET extra_float_digits = 1;\n" + "".join(f"\\echo {MARK}\nSELECT coalesce(json_agg(t), '[]'::json) FROM "
                                          f"({sb.frozen(render_params(sql.strip().rstrip(';'), p))}) t;\n" for p in part)
            out += [json.loads(c) for c in [c.strip() for c in sb._psql(script).split(MARK)[1:]] if c]
        return out
    froz = getattr(sb, "frozen", lambda s: s)
    return [sb.rows(froz(sql), p) for p in plist]


# --------------------------------------------------------------------------- per-item sameness

def _canon(row: dict, drop=("codecop_k", "codecop_rn")) -> str:
    """A row's values in column order. Not by name: the batched statement is written out again by the parser, and on
    ClickHouse an unnamed expression's column name is its text (`formatDateTime(x,'%Y')` against `formatDateTime(x, '%Y')`)."""
    return json.dumps([v for k, v in row.items() if k not in drop], default=str)


def _bag(rows: list[dict]) -> list[str]:
    return sorted(_canon(r) for r in rows)


def _key_of(v) -> str:
    return json.dumps(v, default=str) if not isinstance(v, str) else json.dumps(v)


def split(rows: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(_key_of(r.get("codecop_k")), []).append(r)
    return out


def compare_item(base: list[dict], derived: list[dict], *, has_limit: bool, has_order: bool,
                 full=None, again=None) -> tuple[bool | None, str]:
    """One item's rows against its own run, under the single-statement rules. `full()` -> (baseline rows before its
    LIMIT, derived rows before the per-item LIMIT); `again()` -> the baseline's rows from a second run."""
    if _bag(base) == _bag(derived):
        return True, bench_mod.ROWS
    if has_limit and not has_order:
        return (len(base) == len(derived)), bench_mod.ROWS_ONLY
    if has_limit and has_order and len(base) == len(derived) and full is not None:
        b, d = full()
        if _bag(b) == _bag(d):
            return True, bench_mod.TIES
    if again is not None and _bag(again()) != _bag(base):
        return None, bench_mod.NOT_REPEATABLE
    return False, bench_mod.ROWS


# --------------------------------------------------------------------------- items

def _other_filters_sql(sql: str, key: dict, dialect: str, n: int) -> str | None:
    """SELECT DISTINCT <key> FROM <the member's table> WHERE <its other filters> LIMIT n."""
    from .groupbench import _protect, _unprotect
    from .sqlinfo import conjuncts
    try:
        tree = sqlglot.parse_one(_protect(sql, dialect), read=dialect)
    except Exception:
        return None
    src = tree.args.get("from_") or tree.args.get("from")
    keep = []
    pre = []
    for name in ("prewhere", "where"):
        for c in conjuncts(tree.args.get(name)):
            text = _unprotect(c.sql(dialect=dialect))
            if re.search(r"\{%s\s*:" % re.escape(key["param"]), text):
                continue
            (pre if name == "prewhere" else keep).append(text)
    out = f"SELECT DISTINCT {key['expr']} AS codecop_k FROM {_unprotect(src.this.sql(dialect=dialect))}"
    if pre:
        out += " PREWHERE " + " AND ".join(f"({c})" for c in pre)
    if keep:
        out += " WHERE " + " AND ".join(f"({c})" for c in keep)
    return out + f" ORDER BY codecop_k LIMIT {int(n)}"


def _absent(values: list, typ: str, n: int) -> list:
    t = re.sub(r"^(?:Nullable|LowCardinality)\((.*)\)$", r"\1", typ.strip())
    if re.match(r"^(?:Date|DateTime|timestamp|date|time|Bool|boolean|Enum)", t, re.I):
        return []
    if re.match(r"^(?:UUID|uuid)$", t):
        return [f"00000000-0000-4000-8000-{i:012d}" for i in range(1, n + 1)]
    if NUMERIC.match(t):
        nums = [float(v) for v in values if re.fullmatch(r"-?\d+(?:\.\d+)?", str(v))]
        top = int(max(nums)) if nums else 0
        return [top + 1_000_003 + i for i in range(n)]
    return [f"codecop-absent-{i}" for i in range(1, n + 1)]


def items_for(sb, plan: dict, params: dict, n: int, cfg: dict, seed: list | None = None) -> tuple[list, dict]:
    """N items: `seed` (the driver's values) first, then values the member's table holds under its other filters, then
    items that hold no row and items listed twice. Returns (items, how)."""
    key, dialect = plan["key"], _dialect(plan["engine"])
    absent_n = max(1, int(round(n * cfg["absent_share"]))) if n >= 2 else 0
    dup = min(int(cfg["duplicate_items"]), max(n - 1, 0))
    want = max(n - absent_n - dup, 1)
    items = list(seed or [])[:want]
    if len(items) < want:
        q = _other_filters_sql(plan["cand"]["baseline_sql"], key, dialect, want * 2)
        got = []
        if q:
            others = {k: v for k, v in params.items() if k != key["param"]}
            got = [r.get("codecop_k") for r in sb.rows(getattr(sb, "frozen", lambda s: s)(q), others)]
        seen = {_key_of(v) for v in items}
        for v in got:
            if len(items) >= want:
                break
            if _key_of(v) not in seen:
                items.append(v)
                seen.add(_key_of(v))
    present = len(items)
    absent = _absent(items, key["type"], absent_n)
    items += absent
    items += items[:dup] if present else []
    return items, {"present": present, "absent": len(absent), "repeated": min(dup, present)}


def _n_of(plan: dict, cfg: dict, driver_rows: int | None) -> tuple[int, str]:
    if driver_rows:
        return min(max(driver_rows, cfg["min_items"]), int(cfg["max_items"])), "driver_on_sandbox"
    rows = plan.get("measured_driver_rows")
    if rows and plan["kind"] in ("n_plus_one", "fan_out") and rows >= cfg["min_items"]:
        # the driver is not runnable here: the rows it returned per run in production are the items of one turn
        return min(int(round(rows)), int(cfg["max_items"])), "production_driver_rows"
    measured = plan.get("measured_per_driver_run")
    if measured and plan["kind"] == "per_item" and measured > 1:
        return min(int(round(measured)), int(cfg["max_items"])), "production_per_driver_run"
    return int(cfg["items_typical"]), "setting"


# --------------------------------------------------------------------------- one plan on the sandbox

def _numbers(m: Measurement) -> dict:
    from .groupbench import _numbers as nums
    return nums(m)


def reads_change(base: Measurement, var: Measurement, pages: bool, floor_bytes: int = 0, floor_rows: int = 0) -> dict:
    """Ratios of the reads, and whether they got worse beyond the bench's tolerance (pages decide on PostgreSQL)."""
    rb, rr = bench_mod.read_ratio(var.read_bytes, base.read_bytes), bench_mod.read_ratio(var.read_rows, base.read_rows)
    over_b = rb > bench_mod.WORSE_RATIO and (var.read_bytes - base.read_bytes) > floor_bytes
    over_r = rr > bench_mod.WORSE_RATIO and (var.read_rows - base.read_rows) > floor_rows
    worse = over_b if pages else (over_b or over_r)
    return {"bytes_ratio": None if rb == float("inf") else round(rb, 4), "rows_ratio": None if rr == float("inf") else round(rr, 4),
            "worse": bool(worse), "less": (rb <= bench_mod.WIN_RATIO) if pages else (min(rb, rr) <= bench_mod.WIN_RATIO and not worse)}


def run_variant(sb, plan: dict, variant: dict, items: list, params: dict, base_rows: list[list[dict]], runs: int, cfg: dict,
                base_numbers: dict | None = None) -> dict:
    """The batched statement over `items` in chunks: measured, and every item's rows compared with its own run's.
    `base_numbers`: the N per-item statements' measurement, for the resource profile of a batch that reproduced them."""
    dialect = _dialect(plan["engine"])
    typ, kp = plan["key"]["type"], plan["key"]["param"]
    distinct = list({_key_of(v): v for v in items}.values())
    size = max(int(cfg["chunk_size"]), 1)
    chunks = [distinct[i:i + size] for i in range(0, len(distinct), size)]
    others = {k: v for k, v in params.items() if k != kp}
    marker = variant.get("marker_sql") or variant["sql"].replace("{codecop_items}", f"IN ({MARKER})")
    rec: dict = {"statements": len(chunks), "chunk_size": size}
    ms, rows = [], []
    froz = getattr(sb, "frozen", lambda s: s)
    try:
        for ch in chunks:
            text = with_items(marker, ch, typ, dialect)
            ms.append(sb.measure(text, others, runs))
            if not ms[-1].ok:
                raise QueryError(ms[-1].error)
            rows += sb.rows(froz(text), others)
    except QueryError as e:
        rec["measurement"] = {"ok": False, "error": str(e)[:300]}
        rec["all_match"] = None
        return rec
    rec["measurement"] = _numbers(_sum(ms))
    by = split(rows)
    per = variant.get("per_item") or {}
    has_limit, has_order = bool(per.get("limit")), bool(per.get("order_by"))
    empty_row = None
    if per.get("absent") == "aggregate_over_no_rows":
        # what an item no row holds gets: the member's aggregates over no rows, from its text with the key's filter false
        if variant.get("empty_sql"):
            empty_row = (sb.rows(froz(variant["empty_sql"]), others) or [None])[0]
    unl_cache: dict = {}

    def unlimited_split():
        if "by" not in unl_cache:
            got = []
            for ch in chunks:
                got += sb.rows(froz(with_items(variant["marker_unlimited"], ch, typ, dialect)), others)
            unl_cache["by"] = split(got)
        return unl_cache["by"]
    limit_info = bench_mod.split_limit(plan["cand"]["baseline_sql"]) if has_limit else None
    results, compared = [], {}
    fetched = sum(len(r) for r in base_rows) + len(rows)
    for item, brows in zip(items, base_rows):
        k = _key_of(item)
        drows = by.get(k, [])
        if not drows and empty_row is not None:
            drows = [empty_row]
        if fetched > cfg["max_compare_rows"]:
            results.append(None)
            compared["not compared: too many rows (setting max_compare_rows)"] = compared.get("not compared: too many rows (setting max_compare_rows)", 0) + 1
            continue

        def full(item=item, k=k):
            b = sb.rows(froz(limit_info["sql"]), {**others, kp: str(item)}) if limit_info else []
            return b, unlimited_split().get(k, [])

        def again(item=item):
            return sb.rows(froz(plan["cand"]["baseline_sql"]), {**others, kp: str(item)})
        ok, how = compare_item(brows, drows, has_limit=has_limit, has_order=has_order,
                               full=full if limit_info else None, again=again)
        results.append(ok)
        compared[how] = compared.get(how, 0) + 1
    rec["items_compared"] = sum(1 for r in results if r is not None)
    rec["items_reproduced"] = sum(1 for r in results if r is True)
    rec["items_differ"] = sum(1 for r in results if r is False)
    rec["items_with_rows"] = sum(1 for b in base_rows if b and not (empty_row is not None and _bag(b) == _bag([empty_row])))
    rec["compared"] = compared
    rec["all_match"] = False if False in results else (None if (None in results or not results) else True)
    if rec["all_match"] is True and rec["items_with_rows"] == 0:
        rec["all_match"], rec["why"] = None, "no item selected a row: nothing to compare"
    if rec["all_match"] is True and base_numbers is not None and getattr(sb, "resource_cfg", None):
        # CPU and memory of the N per-item statements against the batched one(s), interleaved, as a candidate has them
        from . import resources as resources_mod
        before = [(plan["cand"]["baseline_sql"], {**others, kp: str(item)}) for item in items]
        after = [(with_items(marker, ch, typ, dialect), others) for ch in chunks]
        try:
            rec["resources"] = resources_mod.many_vs_one(sb, before, after, dict(base_numbers or {}), rec["measurement"])
        except QueryError as e:
            rec["resources"] = {"measured": False, "why": "server_error", "error": str(e)[:200]}
    return rec


def run_plan(sb, plan: dict, runs: int, cfg: dict, log=lambda msg: None, tables: list[dict] | None = None,
             loaded: set | None = None, profile: dict | None = None) -> dict:
    """A member on the typical and the heavy run: N statements against the batched statement(s)."""
    from . import fidelity
    if plan.get("write_loop"):
        return loopwrites.run_plan(sb, plan, cfg, log, tables)
    if plan.get("mongo_loop"):
        from . import loopmongo
        return loopmongo.run_read(sb, plan, cfg, log, tables)
    started = time.monotonic()
    out = {"id": plan["id"], "pattern": plan["pattern"], "fingerprint": plan["fingerprint"], "site_id": plan["site_id"], "runs": {}, "variants": []}
    if plan.get("skip"):
        out["skip"] = plan["skip"]
        return out
    bad = [t for t in tables or [] if not t.get("ok") and t["name"] in (plan["cand"].get("tables") or [])]
    if bad:
        out["skip"], out["tables_not_built"] = "sandbox_table_not_loaded", [t["name"] for t in bad]
        return out
    params = fidelity.params_of(plan["cand"], profile or {})
    kp = plan["key"]["param"]
    for name, where in (plan["cand"].get("synthesized") or {}).items():
        if name == kp or name in params:
            continue
        # the value most of the sandbox's rows hold: the statement then selects rows, as a typical run does
        q = (f"SELECT {where['column']} AS v FROM {where['table']} WHERE {where['column']} IS NOT NULL "
             f"GROUP BY {where['column']} ORDER BY count(*) DESC LIMIT 1")
        try:
            got = sb.rows(q)
        except QueryError as e:
            out["skip"], out["error"] = "sandbox_could_not_run", str(e)[:200]
            return out
        if not got:
            out["skip"] = "parameters_match_no_rows"
            return out
        params[name] = got[0]["v"]
    # N from the driver: its own result on the sandbox data, when it is loaded with the member
    driver_rows, seed = None, None
    d = plan.get("driver")
    if d is not None and plan["kind"] in ("n_plus_one", "fan_out") and loaded is not None and set(d.get("tables") or []) <= loaded:
        try:
            got = sb.rows(getattr(sb, "frozen", lambda s: s)(d["baseline_sql"]), fidelity.params_of(d, profile or {}))
            driver_rows = len(got)
            col = plan["key"]["column"].lower()
            names = [c for c in (got[0].keys() if got else []) if c.lower() == col or c.lower().endswith("_" + col) or col.endswith("_" + c.lower())]
            if names:
                seed = [r.get(names[0]) for r in got if r.get(names[0]) is not None]
            out["driver"] = {"finding": d.get("finding"), "rows": driver_rows, "values_used": bool(names)}
        except QueryError as e:
            out["driver"] = {"finding": d.get("finding"), "error": str(e)[:200]}
    n, basis = _n_of(plan, cfg, driver_rows)
    heavy_n = min(max(int(round(n * cfg["heavy_factor"])), n), int(cfg["max_items"]))
    out["items_basis"] = basis
    if plan.get("measured_per_driver_run") is not None:
        out["production_per_driver_run"] = plan["measured_per_driver_run"]
    for which, count in (("typical", n), ("heavy", heavy_n)):
        items, how = items_for(sb, plan, params, count, cfg, seed)
        plist = [{**params, kp: str(v)} for v in items]
        base = measure_many(sb, plan["cand"]["baseline_sql"], plist)
        brows = rows_many(sb, plan["cand"]["baseline_sql"], plist) if base.ok else []
        out["runs"][which] = {"items": len(items), **how, "statements": len(items), "baseline": _numbers(base), "_items": items, "_rows": brows}
    for i, v in enumerate(plan.get("variants") or []):
        rec = {"index": i, "rule": v.get("rule"), "source": v.get("source", "mechanical")}
        said = {}
        for which in ("typical", "heavy"):
            r = out["runs"][which]
            if not r["baseline"].get("ok"):
                rec[which] = {"measurement": {"ok": False, "error": r["baseline"].get("error", "")}, "all_match": None}
                said[which] = ("failed", r["baseline"].get("error", ""))
                continue
            got = run_variant(sb, plan, v, r["_items"], params, r["_rows"], runs, cfg, base_numbers=r["baseline"] if which == "typical" else None)
            got["statements_before"], got["statements_after"] = r["statements"], got.get("statements")
            base_m = Measurement(**{k: r["baseline"][k] for k in ("ok", "read_rows", "read_bytes", "result_rows") if k in r["baseline"]})
            var_d = got.get("measurement") or {}
            var_m = Measurement(ok=bool(var_d.get("ok")), read_rows=var_d.get("read_rows", 0), read_bytes=var_d.get("read_bytes", 0),
                                error=var_d.get("error", ""))
            if var_m.ok:
                got["reads"] = reads_change(base_m, var_m, getattr(sb, "pages_decide", False), getattr(sb, "floor_bytes", 0), getattr(sb, "floor_rows", 0))
            rec[which] = got
            said[which] = _run_verdict(got, var_m)
        rec["verdict"], rec["reason"] = _combined(said)
        out["variants"].append(rec)
        log(f"loop {plan['id']} ({plan.get('symbol') or plan['site_id']}) {v.get('rule')}: {rec['verdict']}: {rec['reason'][:160]}")
    for which in out["runs"]:
        out["runs"][which].pop("_items", None)
        out["runs"][which].pop("_rows", None)
    out["seconds"] = round(time.monotonic() - started, 1)
    return out


def _run_verdict(got: dict, var: Measurement) -> tuple[str, str]:
    if not var.ok:
        return "failed", var.error[:300]
    if got.get("all_match") is False:
        return "rejected", f"{got.get('items_differ')} of {got.get('items_compared')} items got other rows"
    if got.get("all_match") is None:
        return "not_shown", got.get("why") or "; ".join(got.get("compared") or {}) or "not compared"
    r = got.get("reads") or {}
    if r.get("worse"):
        return "reads_more", f"reads x{r.get('bytes_ratio')} the bytes (pages), x{r.get('rows_ratio')} the rows"
    return "same_rows_reads_no_more", f"every item reproduced; reads x{r.get('bytes_ratio')} the bytes, x{r.get('rows_ratio')} the rows"


def _combined(said: dict) -> tuple[str, str]:
    t, h = said.get("typical", ("not_shown", "")), said.get("heavy", ("not_shown", ""))
    both = f"typical run: {t[1]}; heavy run: {h[1]}"
    for bad in ("failed", "rejected"):
        if bad in (t[0], h[0]):
            return bad, both
    if "reads_more" in (t[0], h[0]) and "not_shown" not in (t[0], h[0]):
        return "reads_more", both
    if t[0] == "not_shown" and h[0] == "not_shown":
        return "not_shown", both
    if "not_shown" in (t[0], h[0]):
        # sameness shown on one run only: shown when the other run had no row to compare, else not shown
        shown = h if t[0] == "not_shown" else t
        other = t if t[0] == "not_shown" else h
        if "no item selected a row" in other[1]:
            return shown[0], both
        return "not_shown", both
    return t[0] if t[0] == h[0] else ("reads_more" if "reads_more" in (t[0], h[0]) else t[0]), both


def run_all(sb, plans: list[dict], runs: int, cfg: dict, log, tables, loaded, profile, memo: dict | None = None,
            until: float | None = None) -> list[dict]:
    out = []
    done: dict = memo if memo is not None else {}
    from . import benchorder
    for plan in plans:
        if not plan.get("skip") and (benchorder.checkpoint() or (until is not None and time.monotonic() >= until)):
            break           # the time budget's mode "stop", or max_bench_seconds: the rest stay not benchmarked
        # one statement in several loops, with the same N source, the same driver and the same variants, is run once
        # (otherwise one member of many patterns is benchmarked once per pattern)
        same = None if plan.get("skip") else json.dumps(
            [plan["site_id"], plan.get("finding"), plan.get("kind") if plan.get("driver") else "", (plan.get("driver") or {}).get("finding"),
             plan.get("measured_per_driver_run"), plan.get("measured_driver_rows"), (plan.get("key") or {}).get("param"),
             [v.get("marker_sql") or v.get("sql") for v in plan.get("variants") or []]], default=str)
        if same is not None and same in done:
            out.append({**copy.deepcopy(done[same]), "id": plan["id"], "pattern": plan["pattern"], "fingerprint": plan["fingerprint"],
                        "same_run_as": done[same]["id"]})
            continue
        try:
            out.append(run_plan(sb, plan, runs, cfg, log, tables, loaded, profile))
            if same is not None:
                done[same] = out[-1]
        except SandboxError as e:
            why = sb.revive() if hasattr(sb, "revive") else ""
            out.append({"id": plan["id"], "pattern": plan["pattern"], "fingerprint": plan["fingerprint"], "site_id": plan["site_id"],
                        "skip": "sandbox_could_not_run", "error": f"the sandbox stopped ({why or e})"[:300]})
        except Exception as e:      # noqa: BLE001 -- one plan CodeCop could not handle is its own result, not the end of the run
            out.append({"id": plan["id"], "pattern": plan["pattern"], "fingerprint": plan["fingerprint"], "site_id": plan["site_id"],
                        "skip": "sandbox_could_not_run", "error": f"could not be judged: {type(e).__name__}: {e}"[:300]})
    return out


class Collector:
    """The hook bench.run calls per load group (`after_scale`), with the results kept per scale here. It returns None,
    so the scale's `groups` stay the group benchmark's; cli.py composes the two hooks."""

    def __init__(self, plans: list[dict], runs: int, settings: dict | None = None, log=lambda msg: None):
        self.plans, self.runs, self.cfg, self.log = plans, runs, settings_of(settings), log
        self.by_scale: dict[float, list[dict]] = {}
        self.memo: dict[float, dict] = {}
        self.spent = 0.0                # sandbox seconds of this run's loop benchmark (max_bench_seconds)

    def __call__(self, sb, tables, profile, fraction, findings=None):
        limit = float(self.cfg.get("max_bench_seconds") or 0)
        if limit and self.spent >= limit:
            return None         # bounded: the rest stay not benchmarked (said once, when the bound was reached)
        began = time.monotonic()
        try:
            return self._run(sb, tables, profile, fraction, findings, (began + limit - self.spent) if limit else None)
        finally:
            self.spent += time.monotonic() - began
            if limit and self.spent >= limit:
                self.log(f"loops: time bound of {limit:g} s reached ([loops] max_bench_seconds); the other members are not benchmarked yet")

    def _run(self, sb, tables, profile, fraction, findings, until):
        done = self.by_scale.setdefault(fraction, [])
        seen = {r["id"] for r in done}
        loaded = {t["name"] for t in tables or [] if t.get("ok")}
        from . import benchorder
        todo = benchorder.hottest([p for p in self.plans if p["id"] not in seen and (p.get("skip") or findings is None or p.get("finding") in set(findings)
                                                                                    or ((p.get("synthesized") or p.get("mongo_loop"))
                                                                                        and set(p["cand"]["tables"]) <= loaded))],
                                  lambda p: p.get("finding"))
        if todo:
            self.log(f"{sum(1 for p in todo if not p.get('skip'))} loop member(s) benchmarked: N statements against one batched statement")
        try:
            done.extend(run_all(sb, todo, self.runs, self.cfg, self.log, tables, loaded, profile, self.memo.setdefault(fraction, {}), until=until))
        except Exception as e:      # the loop benchmark never stops the bench
            for p in todo:
                done.append({"id": p["id"], "pattern": p["pattern"], "fingerprint": p["fingerprint"], "site_id": p["site_id"],
                             "skip": "sandbox_could_not_run", "error": str(e)[:300]})
        return None

    def last(self) -> list[dict]:
        return self.by_scale[max(self.by_scale)] if self.by_scale else []


# --------------------------------------------------------------------------- outcome

def member_outcome(plan: dict, result: dict | None) -> dict:
    if plan.get("write_loop"):
        return loopwrites.member_outcome(plan, result)

    def done(state, reason, **evidence):
        return {"state": state, "reason": reason, "next_step": NEXT_STEP[reason], **({"evidence": evidence} if evidence else {})}
    if plan.get("skip"):
        o = done("not_judged", plan["skip"])
        if plan.get("next_step"):
            o["next_step"] = plan["next_step"]
        return o
    if result is None:
        return done("not_judged", "bench_not_run")
    if result.get("skip"):
        return done("not_judged", result["skip"])
    vs = result.get("variants") or []
    if not vs:
        return done("not_judged", "loop_variants_not_asked")
    wins = [v for v in vs if v["verdict"] == "same_rows_reads_no_more"]
    if wins:
        return done("fixed", "batch_verified", variant=wins[0]["index"])
    if any(v["verdict"] == "rejected" for v in vs):
        return done("blocked", "loop_item_not_reproduced")
    if any(v["verdict"] == "reads_more" for v in vs):
        return done("blocked", "batch_reads_more", tradeoff=True)
    if all(v["verdict"] == "failed" for v in vs):
        return done("not_judged", "sandbox_could_not_run")
    empty = all(((result.get("runs") or {}).get(w) or {}).get("baseline", {}).get("result_rows", 0) == 0 for w in ("typical", "heavy"))
    return done("not_judged", "parameters_match_no_rows" if empty else "sameness_not_shown")


ORDER = ("loop_item_not_reproduced", "batch_reads_more", "loop_batch_misses_writes", "loop_body_does_more", "sandbox_could_not_run", "sameness_not_shown", "parameters_match_no_rows",
         "loop_variants_not_asked", "loop_key_not_found", "loop_member_not_runnable", "statement_known_at_run_time",
         "sandbox_table_not_loaded", "bench_not_run",
         "other_engine_run", "engine_not_benchmarkable", "loop_sized_by_assumption", "negligible_gain", "batch_verified")


def engine_reason(engine_of_pattern: str, bench_engine: str | None) -> str | None:
    """Why a pattern (or member) on this engine is not this benchmark's to judge: an engine CodeCop has no sandbox for,
    or another one than the benchmark's. None when it is (or when nothing names its engine)."""
    from . import engines
    if not engine_of_pattern or engine_of_pattern == "mixed":
        return None
    if engine_of_pattern not in engines.supported():
        return "engine_not_benchmarkable"
    if bench_engine and engine_of_pattern != bench_engine:
        return "other_engine_run"
    return None


def pattern_outcome(p: dict, members: list[dict], cfg: dict, bench_engine: str | None = None) -> dict:
    # a pattern on an engine CodeCop has no sandbox for is not judged whatever its loop looks like; one on another engine than
    # this benchmark's is said by its members (a member may still be a candidate of this one)
    why_engine = engine_reason(p.get("engine") or "", None)
    if why_engine:
        return {"state": "not_judged", "reason": why_engine, "next_step": NEXT_STEP[why_engine], "engine": p.get("engine")}
    ok, why = qualify(p, cfg)
    if ok is False:
        return {"state": "not_judged", "reason": why, "next_step": NEXT_STEP[why]}
    per = (p.get("measured") or {}).get("executions_per_driver_run")
    if per is not None and per <= cfg["min_items_per_run_measured"]:
        return {"state": "nothing_to_gain", "reason": "one_item_per_run", "next_step": "none"}
    outs = [m["outcome"] for m in members if m.get("outcome")]
    if not outs:
        return {"state": "not_judged", "reason": "bench_not_run", "next_step": NEXT_STEP["bench_not_run"]}
    fixed = sum(1 for o in outs if o["state"] == "fixed")
    worst = min(outs, key=lambda o: ORDER.index(o["reason"]) if o["reason"] in ORDER else len(ORDER))
    out = dict(worst)
    out["evidence"] = {**(worst.get("evidence") or {}), "members_fixed": fixed, "members": len(outs)}
    return out


# --------------------------------------------------------------------------- loops.json and patterns.json

def _public_variant(v: dict) -> dict:
    return {k: v[k] for k in ("rule", "source", "sql", "per_item", "key_expr", "change") if k in v}


def results_doc(patterns_doc: dict, plans: list[dict], results: list[dict], settings: dict | None = None,
                generated_at: str | None = None, engine: str | None = None) -> dict:
    """loops.json: per qualifying pattern, its members' plans, results and outcomes. `engine`: the benchmark's (default:
    the plans')."""
    cfg = settings_of(settings)
    engine = engine or next((x.get("engine") for x in plans if x.get("engine")), None)
    by_id = {r["id"]: r for r in results}
    out = []
    for p in patterns_doc.get("patterns") or []:
        ok, _ = qualify(p, cfg)
        if ok is None:
            continue
        members = []
        for plan in [x for x in plans if x["fingerprint"] == p["fingerprint"]]:
            r = by_id.get(plan["id"])
            m = {"site_id": plan["site_id"], "file": plan.get("file"), "line": plan.get("line"), "symbol": plan.get("symbol"),
                 "tables": plan.get("tables"), "finding": None if plan.get("synthesized") else plan.get("finding"),
                 **({"runnable_by_rule": True} if plan.get("synthesized") else {}), **({"why_not_runnable": plan["why"]} if plan.get("why") else {}),
                 "key": {k: plan["key"][k] for k in ("column", "param", "type", "expr")} if plan.get("key") else None,
                 "key_basis": plan.get("key_basis"), "no_rule": plan.get("no_rule"),
                 **({"sql_from": "agent"} if plan.get("sql_from") == "agent" else {}),
                 **({"path_confirmed": "agent"} if plan.get("path_confirmed") else {}),
                 "variants": [_public_variant(v) for v in plan.get("variants") or []], "result": r}
            m["outcome"] = member_outcome(plan, r)
            wrote = sorted(set(p.get("loop_writes") or []) & {re.sub(r'[`"]', "", t).split(".")[-1].lower() for t in plan.get("tables") or []})
            if m["outcome"]["state"] == "fixed" and wrote:
                # every item's rows were reproduced with the reads alone; the loop also writes these tables. When each of
                # those writes changes only the rows of its own item (an UPDATE or DELETE whose WHERE fixes the column the
                # read takes the item on), an earlier item never writes a row a later item reads, and the batched read
                # gives each item what its own read gave: the win stands. Otherwise (an INSERT, a write keyed otherwise, a
                # write CodeCop cannot read) the batch may miss what an earlier item wrote: it needs the writes moved first.
                m["outcome"] = _with_loop_writes(m["outcome"], p, plan, wrote)
            members.append(m)
        entry = {"fingerprint": p["fingerprint"], "id": p.get("id"), "kind": p["kind"], "engine": p.get("engine") or "", "members": members}
        entry["outcome"] = pattern_outcome(p, members, cfg, engine)
        out.append(entry)
    return {"schema_version": SCHEMA_VERSION, "generated_at": generated_at or now(), "settings": cfg, "patterns": out,
            "outcomes": summarize(out)}


def _with_loop_writes(outcome: dict, p: dict, plan: dict, wrote: list[str]) -> dict:
    keys = p.get("loop_write_keys")
    col = str((plan.get("key") or {}).get("column") or "").lower()
    if keys is None or not col:
        return {"state": "not_judged", "reason": "loop_writes_rows_it_reads", "next_step": NEXT_STEP["loop_writes_rows_it_reads"],
                "evidence": {"tables": wrote, "reads_alone": "batch_verified"}}
    writes_ = [w for t in wrote for w in keys.get(t) or []]
    unsafe = [w for w in writes_ if w.get("kind") not in ("update", "delete") or col not in (w.get("eq") or [])]
    ev = {**(outcome.get("evidence") or {}), "tables": wrote, "reads_alone": "batch_verified", "key_column": col,
          "writes": [{k: w.get(k) for k in ("site_id", "file", "line", "kind", "eq") if w.get(k) is not None} for w in (unsafe or writes_)[:8]]}
    if writes_ and not unsafe:
        return {**outcome, "evidence": {**ev, "writes_keyed_per_item": True}}
    return {"state": "blocked", "reason": "loop_batch_misses_writes", "next_step": NEXT_STEP["loop_batch_misses_writes"], "evidence": ev}


def summarize(entries: list[dict]) -> dict:
    states = {s: 0 for s in REASONS}
    reasons: dict[str, int] = {}
    for e in entries:
        o = e.get("outcome") or {}
        if o:
            states[o["state"]] += 1
            reasons[o["reason"]] = reasons.get(o["reason"], 0) + 1
    return {"states": states, "reasons": reasons}


def load(out_dir) -> dict | None:
    from pathlib import Path
    f = Path(out_dir) / FILE
    try:
        return json.loads(f.read_text()) if f.exists() else None
    except (OSError, ValueError):
        return None


def batch_summary(entry: dict | None, p: dict, cfg: dict) -> dict:
    """The `batch` field a pattern carries in patterns.json: whether it qualifies and, after `codecop bench`, its outcome,
    the statements and reads before and after (typical and heavy run) and the per-item sameness of each member."""
    ok, why = qualify(p, cfg)
    out = {"qualifies": bool(ok), **({"why_not": why} if why else {}), "members_qualifying": len(qualifying_members(p)) if ok else 0}
    if entry is None:
        o = pattern_outcome(p, [], cfg) if ok is not None else None
        if o:
            out["outcome"] = o
        return out
    out["outcome"] = entry.get("outcome")
    rows = []
    for m in entry.get("members") or []:
        r = m.get("result") or {}
        o = m.get("outcome") or {}
        row = {"site_id": m["site_id"], "file": m.get("file"), "line": m.get("line"), "symbol": m.get("symbol"),
               "key": (m.get("key") or {}).get("column"), "key_basis": m.get("key_basis"), "state": o.get("state"),
               "reason": o.get("reason"), "next_step": o.get("next_step"), "items_basis": r.get("items_basis"),
               "production_per_driver_run": r.get("production_per_driver_run"), "driver": r.get("driver"),
               "sql_from": m.get("sql_from"), "path_confirmed": m.get("path_confirmed"), "why_not_runnable": m.get("why_not_runnable")}
        w = (o.get("evidence") or {}).get("worth")
        if isinstance(w, dict):
            # how the loop's items were counted for its worth (loopworth.py): a count from the code or data, or none
            row["sizing"] = {k: w[k] for k in ("items", "items_basis", "saved_per_item_ms", "saved_ms", "saved_ms_at", "sized_by_assumption")
                             if w.get(k) is not None}
        vi = (o.get("evidence") or {}).get("variant")
        recs = r.get("variants") or []
        rec = recs[vi] if vi is not None and vi < len(recs) else (recs[0] if recs else None)
        if rec:
            v = (m.get("variants") or [])[rec["index"]] if rec["index"] < len(m.get("variants") or []) else {}
            row["rule"], row["source"] = rec.get("rule"), rec.get("source")
            row["sql"] = v.get("sql")
            row["per_item"] = v.get("per_item")
            row["verdict"] = rec.get("verdict")
            for which in ("typical", "heavy"):
                x = rec.get(which) or {}
                run = (r.get("runs") or {}).get(which) or {}
                row[which] = {"items": run.get("items"), "present": run.get("present"), "absent": run.get("absent"), "repeated": run.get("repeated"),
                              "statements_before": x.get("statements_before"), "statements_after": x.get("statements_after"),
                              "read_bytes_before": (run.get("baseline") or {}).get("read_bytes"), "read_rows_before": (run.get("baseline") or {}).get("read_rows"),
                              "read_bytes_after": (x.get("measurement") or {}).get("read_bytes"), "read_rows_after": (x.get("measurement") or {}).get("read_rows"),
                              "items_compared": x.get("items_compared"), "items_reproduced": x.get("items_reproduced"),
                              "items_differ": x.get("items_differ"), "items_with_rows": x.get("items_with_rows"),
                              "same_rows": x.get("all_match"), "reads_worse": (x.get("reads") or {}).get("worse")}
        elif m.get("variants"):
            v = m["variants"][0]
            row["rule"], row["sql"], row["per_item"] = v.get("rule"), v.get("sql"), v.get("per_item")
        if m.get("no_rule"):
            row["no_rule"] = m["no_rule"]
        rows.append({k: v for k, v in row.items() if v is not None})
    out["members"] = rows
    return out


def merge(patterns_doc: dict, loops_doc: dict | None, settings: dict | None = None) -> dict:
    """patterns.json with each loop pattern's `batch` (whether it qualifies; with loops.json, its results), joined by
    fingerprint. Patterns of other kinds are left as they are."""
    cfg = settings_of(settings)
    if loops_doc and (loops_doc.get("agent_paths") or loops_doc.get("agent_statements")):
        with_agent_statements(patterns_doc, loops_doc)      # a path the agent confirmed qualifies the pattern, said as the agent's
    entries = {e["fingerprint"]: e for e in (loops_doc or {}).get("patterns") or []}
    for p in patterns_doc.get("patterns") or []:
        ok, _ = qualify(p, cfg)
        if ok is None:
            continue
        p["batch"] = batch_summary(entries.get(p["fingerprint"]), p, cfg)
        if p["batch"].get("outcome", {}).get("state") == "fixed" and "batched_query_not_benchmarked" in (p.get("unknowns") or []):
            p["unknowns"] = [u for u in p["unknowns"] if u != "batched_query_not_benchmarked"]
    if loops_doc:
        patterns_doc["batch_outcomes"] = loops_doc.get("outcomes")
        patterns_doc["batch_generated_at"] = loops_doc.get("generated_at")
    return patterns_doc


# --------------------------------------------------------------------------- the paid step (never run here)

ASK_REASONS = ("loop_variants_not_asked", "loop_key_not_found", "loop_item_not_reproduced", "batch_reads_more")


def needs_agent(loops_doc: dict, patterns_doc: dict | None = None) -> list[tuple[dict, dict]]:
    """(pattern entry, member) pairs the paid step is asked about, one per member call site (one statement in several
    loops is asked about once): `ask` says what is asked.

      batch      the member runs but no rule batched it, the rule's key was not found, its batch lost an item or reads
                 more: the batched statement (and the key)
      statement  the member has no runnable form by rule (an ORM call not translated, a run-time part, a table
                 without a definition): the per-item statement with its key parameter, and the batched statement
      path       the loop's calls were guessed or the item was not traced to the query (`loop_not_traced`): whether
                 the loop reaches the member with the item (yes/no with the chain), and both statements
    """
    out, seen = [], set()
    asked = {str(x) for x in (loops_doc or {}).get("agent_asked_sites") or []}
    has_batch = set((loops_doc or {}).get("agent_variants") or {})

    def was_asked(sid: str, ask: str) -> bool:
        # each kind of question once per call site: a site asked about its path that then qualifies, with no batched
        # statement in that answer, is asked for the batched one (an entry without a kind is an older ledger's)
        if ask == "batch":
            return f"{sid}:batch" in asked or sid in has_batch
        return f"{sid}:{ask}" in asked or sid in asked
    by_fp = {p.get("fingerprint"): p for p in (patterns_doc or {}).get("patterns") or []}
    for e0 in (loops_doc or {}).get("patterns") or []:
        p = by_fp.get(e0.get("fingerprint")) or {}
        e = {**e0, "loops": e0.get("loops") or p.get("loops"), "driver": e0.get("driver") or p.get("driver")}
        if e0.get("kind") == loopwrites.KIND:
            # write loops: the per-item write when rules have no text for it, the batched write when no rule batches it;
            # proven by the write benchmark (the table's final state after N per-item writes against the batched one)
            for m in e.get("members") or []:
                o = m.get("outcome") or {}
                if m.get("agent_asked") or m["site_id"] in seen or (m.get("engine") or e.get("engine") or "postgres") != "postgres":
                    continue
                if o.get("reason") in ("loop_member_not_runnable", "statement_known_at_run_time") and not was_asked(m["site_id"], "statement"):
                    out.append((e, {**m, "ask": "statement", "write": True}))
                elif o.get("reason") == "write_loop_no_rule" and not was_asked(m["site_id"], "batch"):
                    out.append((e, {**m, "ask": "batch", "write": True}))
                else:
                    continue
                seen.add(m["site_id"])
            continue
        for m in e.get("members") or []:
            o = m.get("outcome") or {}
            if m.get("agent_asked") or m["site_id"] in seen:
                continue
            if o.get("reason") in ASK_REASONS and m.get("finding") and not was_asked(m["site_id"], "batch"):
                out.append((e, {**m, "ask": "batch"}))
            elif o.get("reason") == "loop_member_not_runnable" and not was_asked(m["site_id"], "statement"):
                out.append((e, {**m, "ask": "statement"}))
            else:
                continue
            seen.add(m["site_id"])
    for p in (patterns_doc or {}).get("patterns") or []:
        ok, why = qualify(p, None)
        if ok is not False or why != "loop_not_traced" or engine_reason(p.get("engine") or "", None) or p.get("kind") == loopwrites.KIND:
            continue
        e = {"fingerprint": p["fingerprint"], "id": p.get("id"), "kind": p.get("kind"), "engine": p.get("engine") or "",
             "loops": p.get("loops"), "driver": p.get("driver")}
        for m in p.get("members") or []:
            if m.get("verified") is True and m.get("depends_on_loop_var") is True or m.get("path_confirmed") or m["site_id"] in seen \
                    or was_asked(m["site_id"], "path"):
                continue
            if m.get("depends_on_loop_var") is False:
                continue        # traced: the item does not reach this statement
            out.append((e, {**m, "ask": "path"}))
            seen.add(m["site_id"])
    return out


def estimate(loops_doc: dict, settings: dict | None = None, patterns_doc: dict | None = None) -> dict:
    """What the paid step would ask and its cost at API rates: per member call site, a low and a high figure (settings
    agent_cost_per_member_usd_low / _high); `calls`: the agent calls it takes (agent_sites_per_call per call)."""
    cfg = settings_of(settings)
    todo = needs_agent(loops_doc, patterns_doc)
    n = len(todo)
    per = max(int(cfg["agent_sites_per_call"]), 1)
    asks: dict[str, int] = {}
    for _, m in todo:
        asks[m["ask"]] = asks.get(m["ask"], 0) + 1
    return {"patterns": len({e["fingerprint"] for e, _ in todo}), "members": n, "asks": asks, "calls": -(-n // per) if n else 0,
            "cost_low_usd": round(n * cfg["agent_cost_per_member_usd_low"], 2), "cost_high_usd": round(n * cfg["agent_cost_per_member_usd_high"], 2),
            "ids": sorted({e.get("id") or e["fingerprint"] for e, _ in todo})}


def _lines(root, file: str, line: int, before: int, after: int) -> str:
    from .patterns import Source
    got = Source(root, 3).lines(file or "") if root else None
    if not got:
        return ""
    lo, hi = max(int(line) - 1 - before, 0), min(int(line) + after, len(got))
    return "\n".join(f"{i + 1:>5}  {got[i]}" for i in range(lo, hi))


def _table_text(inventory: dict | None, rank: dict | None, name: str, max_cols: int) -> str:
    bare = re.sub(r'[`"]', "", name or "").split(".")[-1].lower()
    for d in (rank or {}).get("table_definitions") or []:
        if d["name"].split(".")[-1].lower() == bare:
            return d.get("create_sql") or ""
    from .definitions import _schema_tables
    t = _schema_tables(inventory).get(bare)
    if not t:
        return ""
    cols = ", ".join(f"{c.get('name')} {c.get('type') or '?'}" for c in (t.get("columns") or [])[:max_cols])
    more = len(t.get("columns") or []) - max_cols
    return (f"table {t.get('name')} ({cols}{f', ... {more} more' if more > 0 else ''}); primary key {t.get('primary_key') or '?'}; "
            f"indexes {[ix.get('columns') for ix in t.get('indexes') or []][:8]}; defined at {(t.get('defined_at') or [''])[0]}")


def prompt(loops_doc: dict, rank: dict, engine: str, version: str, settings: dict | None = None, *, patterns_doc: dict | None = None,
           inventory: dict | None = None, root=None, todo: list | None = None) -> str:
    cfg = settings_of(settings)
    by_site = {str(c.get("id")): c for c in (rank or {}).get("candidates") or []}
    by_finding = {c.get("finding"): c for c in (rank or {}).get("candidates") or []}
    sites = {s.get("id"): s for s in (inventory or {}).get("call_sites") or []}
    parts = []
    for e, m in (todo if todo is not None else needs_agent(loops_doc, patterns_doc)):
        c = by_finding.get(m.get("finding")) or by_site.get(m["site_id"]) or {}
        s = sites.get(m["site_id"]) or {}
        lp = (e.get("loops") or [{}])[0] if e.get("loops") else {}
        key = m.get("key") or {}
        ask = m.get("ask", "batch")
        lines = [f"### site {m['site_id']} · pattern {e.get('id')} ({e.get('kind')}) · ask: {ask}",
                 f"The statement at {m.get('file')}:{m.get('line')} ({m.get('symbol') or ''}) runs once per item of the loop at "
                 f"{lp.get('file')}:{lp.get('line')}" + (f" (over `{lp.get('over')}`, item `{', '.join(lp.get('vars') or [])}`)" if lp.get("over") else "")
                 + (f"; call chain from the loop: {' <- '.join(m.get('path') or [])}" if m.get("path") else "") + "."]
        if ask == "path":
            lines.append("CodeCop could not trace this path (a guessed call, a callback, or the item lost on the way). Read the code: say "
                         "whether the loop reaches this statement once per item and whether the item (or a field of it) reaches the "
                         "statement's filter; give the chain of calls you followed.")
            if (s.get("orm") or {}).get("operation") == "lazy_load":
                lines.append("This is a lazy load of an ORM relationship: say `reaches` false when the query that loaded these "
                             "instances eager-loads the relationship (joinedload, selectinload, select_related, prefetch_related, "
                             "an eager `lazy=` on the relationship), since then no statement runs per item.")
        if s.get("orm"):
            o = s["orm"]
            lines.append(f"ORM call: `{s.get('expr') or s.get('sink')}` ({o.get('library')} {o.get('operation')} on {o.get('model_or_table')}"
                         + (f"; {o.get('notes')}" if o.get("notes") else "") + ")")
        if c.get("baseline_sql"):
            lines.append("The statement as CodeCop runs it:\n```sql\n" + for_prompt(c["baseline_sql"], cfg["agent_max_sql_chars"], "loops.agent_max_sql_chars") + "\n```")
            if key:
                lines.append(f"The item is parameter `{key.get('param')}` ({key.get('column')}).")
        elif s.get("sql"):
            lines.append("CodeCop's reading of it (`«expr»` is a part known only at run time):\n```sql\n" + for_prompt(s["sql"], cfg["agent_max_sql_chars"], "loops.agent_max_sql_chars") + "\n```")
        if m.get("write"):
            lines.append("This is a WRITE loop (see \"Write loops\" above): answer `statement` with the per-item write"
                         + (" and `sql` with the batched write" if ask == "batch" else ", and `sql` with the batched write when one exists") + ".")
        if m.get("why_not_runnable"):
            lines.append(f"Why CodeCop could not run it by rule: {m['why_not_runnable']}")
        if m.get("no_rule"):
            lines.append(f"No batching rule applies: {m['no_rule']}")
        code = _lines(root, m.get("file") or "", int(m.get("line") or 0), int(cfg["agent_context_lines"]), int(cfg["agent_context_lines"]))
        if code:
            lines.append(f"Code around the statement ({m.get('file')}):\n```\n{code}\n```")
        if lp.get("file") and (lp.get("file"), lp.get("line")) != (m.get("file"), m.get("line")):
            loop_code = _lines(root, lp["file"], int(lp.get("line") or 0), 2, int(cfg["agent_context_lines"]))
            if loop_code:
                lines.append(f"The loop ({lp['file']}):\n```\n{loop_code}\n```")
        for t in (m.get("tables") or s.get("tables") or [])[:6]:
            txt = _table_text(inventory, rank, t, int(cfg["agent_max_columns"]))
            if txt:
                lines.append(f"Table `{t}`: {for_prompt(txt, cfg['agent_max_sql_chars'], 'loops.agent_max_sql_chars')}")
        parts.append("\n".join(lines))
    from . import engines
    eng = engines.get(engine).label if engine else engine
    arr = "`k IN {codecop_items:Array(T)}`" if engine == "clickhouse" else "`k = ANY({codecop_items:T[]})`"
    return (
        f"You are reading loops that run a query once per item, for an automated benchmark on {eng} {version}. The repository is "
        "the current directory; read any file you need. Never connect to a database or run a command against one: CodeCop runs "
        "everything you write in its own sandbox with generated data.\n\n## For each site below, answer\n"
        "- `statement` (when the site asks `statement` or `path`, or CodeCop's statement above is not what the code sends): the ONE "
        "per-item statement the code sends for one item, as a SELECT on the tables named, with every value a parameter "
        "`{name:Type}` (T a type of this engine); `key_param`: the parameter that takes the item; `params`: for every other "
        "parameter, the table and column its value is compared with; `tables`: the tables it reads.\n"
        f"- `sql`: ONE batched statement for all the items (run in chunks), returning every item's rows with a column `codecop_k` "
        f"holding the item each row belongs to; the items are one bound list: {arr}; keep every other parameter with its name "
        "and type. `per_item`: `order_by` and `limit` each item's rows had, and `absent`: `no_rows` or `aggregate_over_no_rows`.\n"
        "- `reaches` and `item_reaches` (when the site asks `path`): true or false, read from the code; `chain`: the calls "
        "from the loop to the statement, as you followed them. Say false when unsure.\n\n## How it is checked\n"
        "CodeCop runs the per-item statement once per item and the batched one once per chunk, splits the result by `codecop_k` and "
        "compares every item's rows (an item with no row and an item listed twice included). A batched statement that changes "
        "any item's rows is not used; one that reads more is a trade-off, never a win. Your claims are recorded as yours.\n"
        "- Use only syntax and functions of this engine and version. Skip a site you cannot answer.\n\n"
        + ("## Write loops\nA site marked WRITE runs an INSERT, upsert, UPDATE or DELETE once per item. For it: `statement` is the ONE "
           "write the code sends for one item, every value a positional parameter `$1`, `$2`, ... (no `{name:Type}`, no literals for "
           "values); `key_param` may be empty. `sql` is ONE statement doing the work of all the items, where each per-item parameter "
           "`$k` becomes an array of the items' values in the same position, typed (`$1::uuid[]`), as in `UPDATE t SET n = u.n FROM "
           "unnest($1::bigint[], $2::text[]) AS u(id, n) WHERE t.id = u.id` or `INSERT ... SELECT * FROM unnest(...) ON CONFLICT ...`. "
           "CodeCop runs the N per-item writes and the batched one in rolled-back transactions on generated rows and compares the "
           "table's final state; a batch that changes it, or that the code cannot use (it reads what it writes, handles one item's "
           "error and goes on, uses RETURNING per item), is not a fix: say so in `change`.\n\n"
           if any(m.get("write") for _, m in (todo if todo is not None else needs_agent(loops_doc, patterns_doc))) else "")
        + "## Sites\n\n"
        + "\n\n".join(parts)
        + "\n\nReturn JSON: {\"members\": [{\"site_id\", \"statement\", \"key_param\", \"params\": {name: {\"table\", \"column\"}}, "
        "\"tables\", \"sql\", \"param\", \"change\", \"per_item\": {\"order_by\", \"limit\", \"absent\"}, \"reaches\", \"item_reaches\", \"chain\"}]}.")


AGENT_SCHEMA = {
    "type": "object", "required": ["members"], "additionalProperties": False,
    "properties": {"members": {"type": "array", "items": {
        "type": "object", "required": ["site_id"], "additionalProperties": False,
        "properties": {"site_id": {"type": "string"}, "param": {"type": "string"}, "sql": {"type": "string"}, "change": {"type": "string"},
                       "statement": {"type": "string"}, "key_param": {"type": "string"},
                       "params": {"type": "object", "additionalProperties": {"type": "object", "additionalProperties": False,
                                                                             "properties": {"table": {"type": "string"}, "column": {"type": "string"}}}},
                       "tables": {"type": "array", "items": {"type": "string"}},
                       "reaches": {"type": "boolean"}, "item_reaches": {"type": "boolean"},
                       "chain": {"type": "array", "items": {"type": "string"}},
                       "per_item": {"type": "object", "additionalProperties": False,
                                    "properties": {"order_by": {"type": "string"}, "limit": {"type": "string"},
                                                   "absent": {"enum": ["no_rows", "aggregate_over_no_rows"]}}}}}}},
}


def agent_variant(sql: str, per_item: dict | None) -> dict | None:
    """An agent's statement in the harness's form: the bound list as the marker the runner fills."""
    m = re.search(r"IN\s*\{codecop_items\s*:\s*Array\([^{}]*\)\}|=\s*ANY\s*\(\s*\{codecop_items\s*:[^{}]*\}\s*\)", sql or "")
    if not m:
        return None
    marker = sql[:m.start()] + f"IN ({MARKER})" + sql[m.end():]
    return {"sql": sql, "marker_sql": marker, "marker_unlimited": marker, "per_item": {"order_by": "", "limit": "", "absent": "no_rows",
                                                                                      "split": "codecop_k", **(per_item or {})}}


# Bumped when the paid step's instructions change in a way that changes answers: every stored loop answer is asked again.
PROMPT_REV = "loops-3"
ANSWER_FIELDS = ("agent_variants", "agent_statements", "agent_paths", "agent_asked_sites", "agent_write_batches")


def prompt_version() -> str:
    from . import verdicts
    return verdicts.prompt_version(PROMPT_REV, json.dumps(AGENT_SCHEMA, sort_keys=True))


def site_text(site: dict | None, member: dict | None = None) -> str:
    """What a member's answer depends on in the code: its SQL as discover read it, else its ORM call."""
    s = site or {}
    return s.get("sql") or s.get("expr") or s.get("sink") or f"{(member or {}).get('file')}:{(member or {}).get('symbol')}"


def site_answer(loops_doc: dict, sid: str) -> dict:
    """Everything the paid step answered for one member call site (loops.json keeps it by site)."""
    paths = {k: v for k, v in (loops_doc.get("agent_paths") or {}).items() if k.endswith(f":{sid}")}
    return {"variants": list((loops_doc.get("agent_variants") or {}).get(sid) or []),
            "statement": (loops_doc.get("agent_statements") or {}).get(sid),
            "write_batch": (loops_doc.get("agent_write_batches") or {}).get(sid),
            "paths": paths, "asks": [a for a in loops_doc.get("agent_asked_sites") or [] if a == sid or str(a).startswith(f"{sid}:")]}


def _drop_site(loops_doc: dict, sid: str) -> None:
    (loops_doc.get("agent_variants") or {}).pop(sid, None)
    (loops_doc.get("agent_statements") or {}).pop(sid, None)
    (loops_doc.get("agent_write_batches") or {}).pop(sid, None)
    for k in [k for k in (loops_doc.get("agent_paths") or {}) if k.endswith(f":{sid}")]:
        loops_doc["agent_paths"].pop(k, None)
    if loops_doc.get("agent_asked_sites"):
        loops_doc["agent_asked_sites"] = [a for a in loops_doc["agent_asked_sites"] if not (a == sid or str(a).startswith(f"{sid}:"))]


def _restore_site(loops_doc: dict, sid: str, rec: dict) -> None:
    _drop_site(loops_doc, sid)
    if rec.get("variants"):
        loops_doc.setdefault("agent_variants", {})[sid] = list(rec["variants"])
    if rec.get("statement"):
        loops_doc.setdefault("agent_statements", {})[sid] = rec["statement"]
    if rec.get("write_batch"):
        loops_doc.setdefault("agent_write_batches", {})[sid] = rec["write_batch"]
    for k, v in (rec.get("paths") or {}).items():
        loops_doc.setdefault("agent_paths", {})[k] = v
    asked = loops_doc.setdefault("agent_asked_sites", [])
    asked += [a for a in rec.get("asks") or [] if a not in asked]


def member_sites(patterns_doc: dict | None, loops_doc: dict | None) -> dict[str, dict]:
    """site id -> {tables, file, symbol} of every loop member the patterns or loops.json name."""
    out: dict[str, dict] = {}
    for src in ((patterns_doc or {}).get("patterns") or [], (loops_doc or {}).get("patterns") or []):
        for p in src:
            for m in p.get("members") or []:
                if m.get("site_id"):
                    out.setdefault(str(m["site_id"]), {"tables": m.get("tables") or [], "file": m.get("file"), "symbol": m.get("symbol")})
    return out


def sync_answers(loops_doc: dict, patterns_doc: dict | None, inventory: dict | None, answers, fresh=False) -> dict:
    """loops.json's answers made to agree with the per-statement answer store (verdicts.Answers): an answer stored for the
    member as it reads now is put back; an answer given for another text of the statement or another definition of a
    table it reads is dropped (asked again); an answer loops.json holds that the store does not (an earlier version
    of CodeCop) is moved into the store once. Returns {restored, dropped, migrated}."""
    from .verdicts import wants_fresh
    sites = {s.get("id"): s for s in (inventory or {}).get("call_sites") or []}
    keys = dict(loops_doc.get("agent_answer_keys") or {})
    pv = prompt_version()
    got = {"restored": 0, "dropped": 0, "migrated": 0}
    for sid, m in member_sites(patterns_doc, loops_doc).items():
        site = sites.get(sid)
        k = answers.key("loop", site_text(site, m), m.get("tables") or (site or {}).get("tables") or [], pv)
        held = site_answer(loops_doc, sid)
        has = bool(held["variants"] or held["statement"] or held["paths"] or held["asks"])
        rec = answers.get(k, fresh, ref=sid, file=m.get("file") or "")
        if rec is not None:
            _restore_site(loops_doc, sid, rec.get("answer") or {})
            keys[sid] = k
            got["restored"] += 1
        elif has and keys.get(sid) not in (None, k):
            _drop_site(loops_doc, sid)          # answered for another statement text or table definition
            keys.pop(sid, None)
            got["dropped"] += 1
        elif has and wants_fresh(fresh, ref=sid, file=m.get("file") or ""):
            _drop_site(loops_doc, sid)          # `--fresh`: asked again
            keys.pop(sid, None)
        elif has:
            answers.put(k, {"kind": "loop", "id": sid, "answer": held, "migrated_from": "loops.json"}, save=False)
            keys[sid] = k
            got["migrated"] += 1
    loops_doc["agent_answer_keys"] = keys
    if got["migrated"]:
        answers.save()
    return got


def ask_agent(loops_doc: dict, patterns_doc: dict, rank: dict, root, runner, *, engine: str, version: str, model: str | None = None,
              max_budget_usd: float | None = None, settings: dict | None = None, inventory: dict | None = None,
              todo: list | None = None, concurrency: int = 1, answers=None) -> dict:
    """The paid step: agent calls for the loop members rules cannot judge (needs_agent, or `todo`: the ones the run's
    queue chose), agent_sites_per_call sites per call, `concurrency` calls at a time, until the budget is spent. What it
    answers is stored by member call site in loops.json for `codecop bench`: `agent_variants` (batched statements),
    `agent_statements` (per-item statements, `sql_from: agent`), `agent_paths` (whether the loop reaches the member with
    its item: `path_confirmed` by the agent, said apart from traced), and in the per-statement answer store (`answers`),
    so a later run pays nothing for an unchanged member. Nothing it says is trusted: the sandbox runs both statements and
    compares every item's rows. A call the budget or the plan's usage limit stopped leaves its sites not asked
    (`not_asked_budget`, `not_asked_limit`)."""
    import threading
    import time as _time
    from concurrent.futures import ThreadPoolExecutor
    from .agent import AgentError, UsageLimitError
    cfg = settings_of(settings)
    todo = needs_agent(loops_doc, patterns_doc) if todo is None else list(todo)
    if not todo:
        return {"asked": 0, "with_variants": 0, "with_statements": 0, "paths": 0, "cost_usd": 0.0, "calls": 0,
                "not_asked_budget": 0, "not_asked_limit": 0}
    per = max(int(cfg["agent_sites_per_call"]), 1)
    store = loops_doc.setdefault("agent_variants", {})
    stmts = loops_doc.setdefault("agent_statements", {})
    paths = loops_doc.setdefault("agent_paths", {})
    asked = loops_doc.setdefault("agent_asked_sites", [])
    keys = loops_doc.setdefault("agent_answer_keys", {})
    ledger = loops_doc.setdefault("agent", {"calls": []})
    sites = {s.get("id"): s for s in (inventory or {}).get("call_sites") or []}
    lock = threading.Lock()
    tot = {"spent": 0.0, "v": 0, "s": 0, "p": 0, "calls": 0, "asked": 0, "budget": 0, "limit": 0}
    stop = threading.Event()
    pv = prompt_version()
    chunks = [todo[i:i + per] for i in range(0, len(todo), per)]

    def one(chunk: list) -> None:
        if stop.is_set():
            with lock:
                tot[tot.get("why") or "budget"] += len(chunk)       # not asked: for what stopped the step
            return
        with lock:
            left = None if max_budget_usd is None else round(float(max_budget_usd) - tot["spent"], 4)
        if left is not None and left <= 0:
            with lock:
                tot["budget"] += len(chunk)
            return
        if hasattr(runner, "tell"):
            runner.tell("loops", len(chunk))
        began = _time.monotonic()
        text = prompt(loops_doc, rank, engine, version, settings, patterns_doc=patterns_doc, inventory=inventory, root=root, todo=chunk)
        try:
            result = runner.run(text, AGENT_SCHEMA, root, model=model, max_budget_usd=left)
        except UsageLimitError:
            with lock:
                tot.setdefault("why", "limit")
                tot["limit"] += len(chunk)
            stop.set()
            return
        except AgentError as e:
            if "budget" not in str(e).lower():
                raise
            stop.set()
            with lock:
                tot["budget"] += len(chunk)
            return
        took = round(_time.monotonic() - began, 1)
        cost = float(getattr(result, "cost_usd", 0) or 0)
        wanted = {m["site_id"]: (e, m) for e, m in chunk}
        answered = {"variants": 0, "statements": 0, "paths": 0}
        with lock:
            tot["spent"] += cost
            tot["calls"] += 1
            for v in (result.output or {}).get("members") or []:
                sid = v.get("site_id")
                if sid not in wanted:
                    continue
                e, m = wanted[sid]
                if m.get("write"):
                    # a write loop: the per-item write (when rules had none) and the batched write with array parameters
                    if (v.get("statement") or "").strip():
                        stmts[sid] = {"sql": v["statement"], "key_param": v.get("key_param") or "", "params": v.get("params") or {},
                                      "tables": [str(t) for t in v.get("tables") or m.get("tables") or []][:12], "write": True, "at": now()}
                        answered["statements"] += 1
                    if (v.get("sql") or "").strip():
                        loops_doc.setdefault("agent_write_batches", {})[sid] = {"sql": v["sql"], "change": (v.get("change") or "")[:200], "at": now()}
                        answered["variants"] += 1
                    continue
                av = agent_variant(v.get("sql") or "", v.get("per_item"))
                if av:
                    store.setdefault(sid, []).append({**av, "site_id": sid, "change": (v.get("change") or "")[:120],
                                                      **({"param": str(v["param"])[:60]} if v.get("param") else {})})
                    answered["variants"] += 1
                if (v.get("statement") or "").strip() and v.get("key_param"):
                    stmts[sid] = {"sql": v["statement"], "key_param": v["key_param"], "params": v.get("params") or {},
                                  "tables": [str(t) for t in v.get("tables") or m.get("tables") or []][:12], "at": now()}
                    answered["statements"] += 1
                if m.get("ask") == "path" and isinstance(v.get("reaches"), bool):
                    paths[f"{e['fingerprint']}:{sid}"] = {"reaches": v["reaches"], "item_reaches": bool(v.get("reaches")) and v.get("item_reaches") is True,
                                                         "chain": [str(x)[:120] for x in v.get("chain") or []][:12], "at": now()}
                    answered["paths"] += 1
            for sid, (_, m) in wanted.items():
                if f"{sid}:{m['ask']}" not in asked:
                    asked.append(f"{sid}:{m['ask']}")
                if answers is not None:
                    site = sites.get(sid)
                    k = answers.key("loop", site_text(site, m), m.get("tables") or (site or {}).get("tables") or [], pv)
                    answers.put(k, {"kind": "loop", "id": sid, "answer": site_answer(loops_doc, sid), "model": getattr(result, "model", "")},
                                save=False)
                    keys[sid] = k
            tot["asked"] += len(chunk)
            tot["v"], tot["s"], tot["p"] = tot["v"] + answered["variants"], tot["s"] + answered["statements"], tot["p"] + answered["paths"]
            ledger["calls"].append({"members": list(wanted), "asks": {a: sum(1 for _, m in chunk if m["ask"] == a) for a in ("batch", "statement", "path")},
                                    "answered": answered, "cost_usd": round(cost, 6), "seconds": took, "model": getattr(result, "model", ""), "at": now()})
        if answers is not None:
            answers.save()

    workers = max(min(int(concurrency or 1), len(chunks)), 1)
    if workers == 1:
        for c in chunks:
            one(c)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for f in [pool.submit(one, c) for c in chunks]:
                f.result()
    ledger["cost_total_usd"] = round(sum(x["cost_usd"] for x in ledger["calls"]), 4)
    return {"asked": tot["asked"], "with_variants": tot["v"], "with_statements": tot["s"], "paths": tot["p"], "cost_usd": round(tot["spent"], 4),
            "calls": tot["calls"], "not_asked_budget": tot["budget"], "not_asked_limit": tot["limit"]}


def with_agent_statements(patterns_doc: dict, loops_doc: dict | None) -> dict:
    """patterns.json carrying what the paid step answered, by member call site: whether the loop reaches the member
    and its item reaches the query (`path_confirmed`, said as the agent's, never as traced), and the per-item
    statement it wrote for a member with no runnable form (`agent_statement`). Also the batched statements
    (with_agent_variants)."""
    paths = (loops_doc or {}).get("agent_paths") or {}
    stmts = (loops_doc or {}).get("agent_statements") or {}
    for p in patterns_doc.get("patterns") or []:
        for m in p.get("members") or []:
            got = paths.get(f"{p.get('fingerprint')}:{m.get('site_id')}")
            if got and m.get("verified") is not True:
                m["path_confirmed"] = {"by": "agent", **{k: got.get(k) for k in ("reaches", "item_reaches", "chain") if k in got}}
            if stmts.get(m.get("site_id")):
                m["agent_statement"] = True
            wb = ((loops_doc or {}).get("agent_write_batches") or {}).get(m.get("site_id"))
            if wb and wb.get("sql"):
                m["agent_write_batch"] = wb["sql"]      # a write loop's batched write the paid step wrote (loopwrites.prepare)
    return with_agent_variants(patterns_doc, loops_doc)


def agent_candidate(site_id: str, st: dict, site: dict | None, definitions: dict[str, dict], engine: str) -> tuple[dict | None, str]:
    """A loop member's per-item statement as the agent wrote it, as a candidate: every parameter `{name:Type}` names
    the column its values are read from (`params`), the tables it reads are loaded. (None, why) otherwise."""
    sql = st.get("sql") or ""
    if not sql.strip() or not re.match(r"^\s*(?:WITH|SELECT)\b", sql, re.I):
        return None, "the agent's per-item statement is not a SELECT"
    names = {m.group(1) for m in PARAM.finditer(sql)}
    key = st.get("key_param")
    if not key or key not in names:
        return None, "the agent's per-item statement does not take the item as a parameter"
    tables = [t.split(".")[-1].lower().strip('"') for t in st.get("tables") or []]
    if not tables or any(t not in definitions for t in tables):
        return None, "a table the agent's statement reads is not loaded in the sandbox"
    params = {}
    for name, where in (st.get("params") or {}).items():
        if name in names and name != key and isinstance(where, dict) and where.get("table") and where.get("column"):
            t = str(where["table"]).split(".")[-1].lower().strip('"')
            if t in definitions:
                params[name] = {"table": definitions[t]["name"], "column": where["column"]}
    types = {m.group(1): m.group(2).strip() for m in PARAM.finditer(sql)}
    # a list parameter with no column (`checkpoint_id <> ALL({ids:text[]})`) is run with the empty list
    fixed = {n: "{}" for n in names - {key} - set(params) if types.get(n, "").endswith("[]")}
    if names - {key} - set(params) - set(fixed):
        return None, "a parameter of the agent's statement names no column to read its values from"
    # the item itself: the loop bench binds it per item, but the statement is also measured on its own (its tables are
    # loaded through it), where `{key:Type}` left unbound was sent as text and failed as a syntax error:
    # the column it equals gives it a value there; a list item runs with the empty list
    eq = [e for e in equalities(sql, _dialect(engine)) or [] if e["param"] == key and e.get("column")]
    if eq and len(tables) == 1 and key not in params:
        params[key] = {"table": definitions[tables[0]]["name"], "column": eq[0]["column"]}
    elif types.get(key, "").endswith("[]"):
        fixed[key] = "{}"
    return {"finding": f"LA-{site_id}", "id": site_id, "tables": [definitions[t]["name"] for t in tables], "baseline_sql": sql,
            "params": dict(fixed), "variants": [], "synthesized": params, "agent_key": key, "sql_from": "agent",
            "site": {"file": (site or {}).get("file"), "line": (site or {}).get("line")},
            "assumptions": ["the per-item statement is the agent's reading of the code (sql_from agent): CodeCop runs it as written; "
                            "that it is what the code sends is the agent's claim, not verified"]}, ""


def with_agent_variants(patterns_doc: dict, loops_doc: dict | None) -> dict:
    """patterns.json carrying the agent's statements for `prepare` (by member call site: one statement in several loops
    is asked about once and benchmarked in each)."""
    store = (loops_doc or {}).get("agent_variants") or {}
    for p in patterns_doc.get("patterns") or []:
        got = [v for m in p.get("members") or [] for v in store.get(m.get("site_id"), [])]
        if got:
            p["agent_batch_variants"] = got
    return patterns_doc


# --------------------------------------------------------------------------- upload

UPLOAD_MEMBER = ("site_id", "file", "line", "symbol", "key", "key_basis", "state", "reason", "next_step", "items_basis",
                 "production_per_driver_run", "rule", "source", "verdict", "no_rule", "sql_from", "path_confirmed", "sizing")
UPLOAD_RUN = ("items", "present", "absent", "repeated", "statements_before", "statements_after", "read_bytes_before", "read_rows_before",
              "read_bytes_after", "read_rows_after", "items_compared", "items_reproduced", "items_differ", "items_with_rows", "same_rows",
              "reads_worse")


def for_upload(batch: dict | None, with_text: bool = True, databases: set[str] | None = None) -> dict | None:
    """A pattern's `batch` for the bundle: codes, counts and places; the batched statement only as normalized text
    (every value ?), and only with `with_text` ([push] observed_text)."""
    if not isinstance(batch, dict):
        return None
    from .observed import strip_databases
    from .sqlinfo import _normalize_text
    out = {k: batch[k] for k in ("qualifies", "why_not", "members_qualifying") if k in batch}
    if batch.get("outcome"):
        o = batch["outcome"]
        out["outcome"] = {k: o[k] for k in ("state", "reason", "next_step") if k in o}
        ev = o.get("evidence") or {}
        if ev:
            out["outcome"]["evidence"] = {k: ev[k] for k in ("members_fixed", "members", "tradeoff") if k in ev}
    rows = []
    for m in batch.get("members") or []:
        q = {k: m[k] for k in UPLOAD_MEMBER if k in m}
        for which in ("typical", "heavy"):
            if isinstance(m.get(which), dict):
                q[which] = {k: m[which][k] for k in UPLOAD_RUN if k in m[which]}
        if isinstance(m.get("per_item"), dict):
            q["per_item"] = {"absent": m["per_item"].get("absent"), "ordered": bool(m["per_item"].get("order_by")),
                             "limited": bool(m["per_item"].get("limit"))}
        if with_text and m.get("sql"):
            text = _normalize_text(re.sub(r"\{\w+\s*:\s*[^{}]+\}", "?", m["sql"]))
            q["normalized_sql"] = strip_databases(text, databases) if databases else text
        d = m.get("driver")
        if isinstance(d, dict):
            q["driver"] = {k: d[k] for k in ("rows", "values_used") if k in d}
        rows.append(q)
    if rows:
        out["members"] = rows
    return out


loopwrites.register()
