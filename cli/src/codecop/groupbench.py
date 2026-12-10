"""Group benchmark: several statements against one combined statement, proven member by member.

The baseline of a group (groups.py) is its members run one after another with one consistent set of parameter values:
the same tenant, the same time window (the lead member's values; a member's parameter bound to the same column takes
the lead's value). The group gets fixtures of its own in the data profile, so the rows those values select exist in
every member's tables, and a heavy run whose values select more rows (`HEAVY_FACTOR`, a setting).

A variant replaces some or all members by fewer statements and declares, for each member it replaces, how that member's
rows are derived from its output:

  {"sql": <one statement>, "setup": [<statements run first, measured too>], "cleanup": [...],
   "members": [{"key": <member key>, "derive": {"select": [<expr AS name>, ...], "where": <filter or "">,
                "having": <filter on the member's own columns or "">, "order_by": <text or "">, "limit": <text or "">}}]}

The harness builds each member's rows from the variant's result (`SELECT <select> FROM (<sql>) WHERE <where>`, then
the member's own HAVING, ORDER BY and LIMIT over its columns) and compares them with the member's own result by the
result hash, with the single-statement rules (bench.Comparison: rows ignoring order; a LIMIT without ORDER BY compares
the count; ties in an ORDER BY compare the rows before the LIMIT; a baseline that disagrees with itself is not judged).
A variant that cannot reproduce every member it replaces is not a win. Members it does not replace run as they are and
are not part of its measurement.

Measured, for the group and the variant, on the typical and the heavy run: rows and bytes read (summed), peak memory
(the largest of the statements, which run one after another), parts and marks selected (summed). The verdict is
bench.verdict on the sums, so on PostgreSQL the pages decide; bench.combined_verdict joins the two runs.

Variants come from rules (`MECHANICAL`) for the clear cases, each proven by the harness, and from a paid agent step for
everything else (`prompt`, `estimate`: never run here).
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import time
import uuid
from .sqlcut import for_prompt
from datetime import datetime, timezone

import sqlglot
from sqlglot import exp

from . import bench as bench_mod
from .engines.base import Measurement, QueryError
from .formerly import code as _code  # next-step codes stored before the rename


def _dialect(engine: str) -> str:
    from .engines import sql_dialect
    return sql_dialect(engine)


SCHEMA_VERSION = 1
DEFAULTS = {
    "heavy_factor": 5.0,            # the group's heavy run selects this many times the rows of its typical run
    "typical_share_floor": 1e-4,    # a group fixture holds at least this share of a table's rows
    "max_share": 0.05,              # ... and at most this share (fixtures share 90% of the row numbers: a large one shrinks the others)
    "max_heavy_share": 0.2,         # the heavy run's fixture at most this share
    "min_rows": 50,                 # ... and at least this many rows
    "max_members_per_variant": 20,  # a mechanical variant combines at most this many members
    "runs": 3,                      # timed runs per statement (the bench's --runs when given)
    "agent_cost_per_member_usd_low": 0.03,      # the paid step's estimate per member statement (rank's measured cost per query)
    "agent_cost_per_member_usd_high": 0.06,
    "agent_max_sql_chars": 60_000,  # a member's statement longer than this is cut in the prompt, and the prompt says so
    "agent_groups_per_call": 8,     # groups asked about in one agent call of the paid step
}
BOOL_DEFAULTS = {"grouping_sets": True, "materialize_cte": True}
MECHANICAL = ("one_select_all_aggregates", "merged_group_by", "conditional_aggregates", "grouping_sets", "materialize_once")
# what a group ends with: the four states of blockers.py, and reasons of its own where the single-statement ones do not fit
REASONS = {
    "fixed": ("verified",),
    "blocked": ("no_variant_reads_less", "fix_results_differ", "group_member_not_reproduced"),
    "not_judged": ("engine_not_benchmarkable", "other_engine_run", "group_member_not_runnable", "group_variants_not_asked", "sameness_not_shown", "sandbox_table_not_loaded",
                   "sandbox_could_not_run", "bench_not_run", "parameters_match_no_rows"),
    "nothing_to_gain": ("already_cheap_measured",),
}
NEXT_STEP = {
    "verified": "merge_the_call_sites",
    "no_variant_reads_less": "ask_agent_for_group_variant",
    "fix_results_differ": "ask_agent_for_group_variant",
    "group_member_not_reproduced": "ask_agent_for_group_variant",
    "engine_not_benchmarkable": "measure_by_hand",
    "other_engine_run": "run_codecop_bench_for_that_engine",
    "group_member_not_runnable": "connect_read_only_pull",
    "group_variants_not_asked": "ask_agent_for_group_variant",
    "sameness_not_shown": "check_parameters_select_rows",
    "sandbox_table_not_loaded": "fix_table_build",
    "sandbox_could_not_run": "read_the_server_error",
    "bench_not_run": "run_codecop_bench",
    "parameters_match_no_rows": "check_parameters_select_rows",
    "already_cheap_measured": "none",
}
WORDS = {
    "verified": "Verified: the combined statement reads less and reproduces every member it replaces",
    "no_variant_reads_less": "Needs another fix: the combined statement does not read meaningfully less",
    "fix_results_differ": "Needs another fix: a member's rows were not reproduced from the combined result",
    "group_member_not_reproduced": "Needs another fix: the combined statement reproduces some members, not all",
    "engine_not_benchmarkable": "Engine not benchmarkable: the group's statements run on an engine CodeCop has no sandbox for (MySQL or SQL Server, say)",
    "other_engine_run": "Not judged in this run: the group's statements run on another engine than this benchmark's; that engine's bench judges it",
    "group_member_not_runnable": "Not judged: a member's statement is not known as it runs (no observed text, no parameters)",
    "group_variants_not_asked": "Not judged: no rule combines these members; the paid agent step was not run",
    "sameness_not_shown": "Not judged: the members' rows could not be compared",
    "sandbox_table_not_loaded": "Not judged: a table of the group could not be built in the sandbox",
    "sandbox_could_not_run": "Not judged: the sandbox refused a statement of the group",
    "bench_not_run": "Not judged: the group was not benchmarked yet",
    "parameters_match_no_rows": "Not judged: the group's parameters select no rows, so sameness is not shown",
    "already_cheap_measured": "Nothing to gain: the group already reads little",
}
STATE_WORDS = {"fixed": "Fixed", "blocked": "Needs another fix", "not_judged": "Could not be judged", "nothing_to_gain": "Nothing to gain"}


def settings_of(config: dict | None) -> dict:
    out = {**DEFAULTS, **BOOL_DEFAULTS}
    for k, v in (config or {}).items():
        if k in DEFAULTS and isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = type(DEFAULTS[k])(v)
        elif k in BOOL_DEFAULTS and isinstance(v, bool):
            out[k] = v
    return out


def short(name) -> str:
    return str(name or "").replace("`", "").replace('"', "").rsplit(".", 1)[-1].lower()


# --------------------------------------------------------------------------- members as runnable statements

def candidates_of(group: dict, candidates: list[dict]) -> dict[str, dict]:
    """member key -> the benchmark candidate that runs it (an observed statement by its shape, a ranked one by its site)."""
    by_hash = {str((c.get("observed") or {}).get("hash")): c for c in candidates if (c.get("observed") or {}).get("hash")}
    by_site = {}
    for c in candidates:
        if c.get("sql_from") != "query_log" and c.get("id"):
            by_site.setdefault(str(c["id"]), c)
    out = {}
    for m in group["members"]:
        c = by_hash.get(str(m.get("hash"))) if m.get("hash") else None
        if c is None and m.get("sql_from") != "query_log":
            # a production statement is run as production ran it, never as the code site it was matched to
            c = next((by_site[s] for s in m.get("site_ids") or [] if s in by_site), None)
        if c is not None and c.get("baseline_sql"):
            out[m["key"]] = c
    return out


PARAM = re.compile(r"\{(\w+)\s*:\s*([^{}]+?)\}")


def _bindings(cand: dict) -> dict[str, tuple]:
    """parameter name -> what it binds: (column, op) when the observed statement says, else the name itself."""
    spec = (cand.get("observed") or {}).get("params") or {}
    out: dict[str, tuple] = {}
    for n, typ in PARAM.findall(cand.get("baseline_sql") or ""):
        if n in out:
            continue
        p = spec.get(n) or {}
        if p.get("column"):
            out[n] = ("col", p["column"], p.get("op") or "")
            continue
        # by name: `val_0` and `val_1` of one statement are two parameters (a tenant, a time), never one; across members
        # the same name and type is taken as the same parameter. The type is part of it: a UUID is never bound as a time.
        typ = re.sub(r"\s+", "", typ).lower()
        key = ("name", re.sub(r"_\d+$", "", n), typ)
        out[n] = ("name", n, typ) if key in out.values() else key
    return out


def unify(members: list[dict], profile: dict | None = None) -> list[dict]:
    """The parameter values each member runs with: the lead's (first) value for every parameter that binds the same
    column the same way (or has the same name), the member's own otherwise."""
    from . import fidelity
    chosen: dict[tuple, object] = {}
    out = []
    for cand in members:
        own = fidelity.params_of(cand, profile or {})
        values = {}
        for name, binding in _bindings(cand).items():
            if name not in own:
                continue
            if binding not in chosen:
                chosen[binding] = own[name]
            values[name] = chosen[binding]
        out.append({**own, **values})
    return out


# --------------------------------------------------------------------------- fixtures for the group's runs

def group_fixtures(plan: dict, profile: dict, cfg: dict) -> list[tuple[str, dict]]:
    """(table, fixture) pairs that make the group's values select rows in every member's tables: per table, the pinned
    columns of every member's own fixture there, with the group's values; a heavy copy with values of its own."""
    from . import fidelity
    out = []
    by_table = {t["name"]: t for t in profile.get("tables") or []}
    for heavy in (False, True):
        fid = plan["id"] + ("~heavy" if heavy else "")
        per_table: dict[str, dict] = {}
        for m in plan["members"]:
            cand, values = m["cand"], m["heavy_params" if heavy else "params"]
            mapping = {str(v): str(values.get(k)) for k, v in (cand.get("params") or {}).items() if k in values}
            for t in cand.get("tables") or []:
                table = by_table.get(t)
                if table is None:
                    continue
                for f in table.get("fixtures") or []:
                    if cand["finding"] not in fidelity._fixture_ids(f.get("id")):
                        continue
                    cur = per_table.setdefault(t, {"id": fid, "values": {}, "share": 0.0, "min_rows": 1,
                                                   "basis": "group: the members' pinned values, with the group's parameter values"})
                    for v in f.get("values") or []:
                        cur["values"].setdefault(v["column"], mapping.get(str(v.get("value")), v.get("value")))
                    cur["share"] = max(cur["share"], float(f.get("share") or 0))
                    cur["min_rows"] = max(cur["min_rows"], int(f.get("min_rows") or 1))
        for t, f in per_table.items():
            factor = cfg["heavy_factor"] if heavy else 1.0
            typical = min(max(f["share"], cfg["typical_share_floor"]), cfg["max_share"])
            f["share"] = round(min(typical * factor, cfg["max_heavy_share"] if heavy else cfg["max_share"]), 6)
            f["min_rows"] = max(int(f["min_rows"] * factor), cfg["min_rows"])
            f["values"] = [{"column": c, "value": v} for c, v in f["values"].items()]
            out.append((t, f))
    return out


def own_values(params: dict, pinned: set[str], plan_id: str, heavy: bool = False) -> dict:
    """The group's own values: every string value a member's fixture pins (a tenant, a key) becomes a value of the
    group's own, so the group's rows are rows of their own and the members' single-statement runs see none of them;
    the heavy run has another one. Numbers, times and values no fixture pins stay."""
    tag = f"~{plan_id.lower()}" + ("h" if heavy else "")
    return {k: (_tagged(v, tag, plan_id) if isinstance(v, str) and v in pinned else v) for k, v in params.items()}


UUID_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
_HEAVY_OF: dict[str, str] = {}        # a group's typical UUID -> its heavy one (heavy_values cannot read a tag off a UUID)


def _tagged(v: str, tag: str, plan_id: str) -> str:
    """A value of the group's own: `v~g-001`, or for a UUID (a uuid column refuses `...~g-001`) a UUID derived from it,
    the same one every time."""
    if not UUID_TEXT.fullmatch(v):
        return f"{v}{tag}"
    import uuid as uuid_mod
    # "qopt:": the seed from before the rename (formerly qopt), kept so the generated values stay the same
    typical = str(uuid_mod.uuid5(uuid_mod.NAMESPACE_URL, f"qopt:{v}~{plan_id.lower()}"))
    heavy = str(uuid_mod.uuid5(uuid_mod.NAMESPACE_URL, f"qopt:{v}~{plan_id.lower()}h"))
    _HEAVY_OF[typical] = heavy
    return heavy if tag.endswith("h") else typical


def missing_step(m: dict) -> str:
    """What would make a member runnable: a pull (code with no observed statement), a place in code (a production
    statement located nowhere: a call-site tag), or an observed candidate of a shape that has a place."""
    if m.get("sql_from") == "query_log":
        return "add_call_site_tag" if m.get("located") in ("none", "likely") else "observe_more_shapes"
    return "connect_read_only_pull" if not m.get("measured") else "observe_more_shapes"


def heavy_values(params: dict, plan_id: str) -> dict:
    """The variant's parameters on the heavy run: a typical group value is followed by its heavy one."""
    tag = f"~{plan_id.lower()}"
    return {k: (f"{v}h" if isinstance(v, str) and v.endswith(tag) else _HEAVY_OF.get(v, v) if isinstance(v, str) else v)
            for k, v in params.items()}


TEXT_TYPE = re.compile(r"^(?:text|varchar|character varying|citext|string|name|json|jsonb|uuid)\b|^(?:string)$", re.I)
TAG_ROOM = 12          # the longest tag a group gives a value: `~` + the group id + `h`
TYPED_LOOKING = re.compile(r"^(?:true|false|t|f|yes|no|on|off|-?\d+(?:\.\d+)?(?:e[+-]?\d+)?|\d{4}-\d{2}-\d{2}(?:[ t][\d:.+-]+z?)?)$", re.I)


def taggable(value: str, col_type: str | None) -> bool:
    """Whether a pinned value can take the group's tag in its column: a text-like column only (a UUID is replaced by a
    derived UUID, never suffixed). A boolean, number, date, enum or a fixed-length string (char(n), FixedString(N))
    refuses `value~g-001`, so it keeps the members' value. Without a known type a value that reads as a boolean, a
    number or a date is left alone too."""
    if col_type:
        from .typedparams import _base
        t = _base(col_type).strip()
        if UUID_TEXT.fullmatch(value):
            return bool(re.match(r"(?i)uuid\b|text\b|varchar|character varying|string$", t))
        n = re.search(r"\((\d+)\)\s*$", t)
        if n and len(value) + TAG_ROOM > int(n.group(1)):
            return False            # varchar(n): the tagged value would not fit
        return bool(TEXT_TYPE.match(t)) and not re.match(r"(?i)uuid\b", t)
    return not TYPED_LOOKING.match(value.strip())


def _pinned(cands: list[dict], profile: dict, columns: dict[str, dict[str, str]] | None = None) -> set[str]:
    """The values the members' fixtures pin that can take the group's tag: a value pinned in any column that cannot
    hold a tagged value (taggable) stays the members' own everywhere, so the group's rows never carry `true~g-001` in
    a boolean column."""
    from . import fidelity
    from .typedparams import _bare
    ids = {c["finding"] for c in cands}
    ok: dict[str, bool] = {}
    for t in profile.get("tables") or []:
        cols = (columns or {}).get(_bare(t.get("name") or "")) or {}
        for f in t.get("fixtures") or []:
            if not ids & set(fidelity._fixture_ids(f.get("id"))):
                continue
            for v in f.get("values") or []:
                value = str(v.get("value"))
                typ = cols.get(str(v.get("column") or "").lower())
                ok[value] = ok.get(value, True) and taggable(value, typ)
    return {v for v, good in ok.items() if good}


def prepare(groups_doc: dict, rank: dict, profile: dict, settings: dict | None = None) -> tuple[dict, list[dict]]:
    """The profile with the groups' fixtures, and the plan of every group whose members can run: members as candidates,
    their unified values, and the mechanical variants. Called before the sandbox is loaded."""
    cfg = settings_of(settings)
    profile = copy.deepcopy(profile)
    plans = []
    from .typedparams import columns_from_definitions
    try:
        columns = columns_from_definitions(rank.get("table_definitions") or [])
    except Exception:       # a definition that does not parse leaves the value-shape rule (taggable without a type)
        columns = {}
    for g in groups_doc.get("groups") or []:
        cands = candidates_of(g, rank.get("candidates") or [])
        runnable = [m for m in g["members"] if m["key"] in cands]
        plan = {"id": g["id"], "fingerprint": g["fingerprint"], "kind": g["kind"], "engine": rank.get("engine") or g.get("engine"),
                "table": g["table"], "member_count": g["member_count"], "runnable": len(runnable), "members": []}
        from .loopbench import engine_reason
        why_engine = engine_reason(g.get("engine") or "", rank.get("engine"))
        if why_engine:
            plan["skip"], plan["group_engine"] = why_engine, g.get("engine")
            plans.append(plan)
            continue
        if len(runnable) < (1 if g["kind"] == "repeated_read" else 2):
            plan["skip"] = "group_member_not_runnable"
            plan["missing"] = [missing_step(m) for m in g["members"] if m["key"] not in cands]
            plans.append(plan)
            continue
        ordered = sorted(runnable, key=lambda m: -int((m.get("measured") or {}).get("read_bytes") or 0))
        values = unify([cands[m["key"]] for m in ordered], profile)
        pinned = _pinned([cands[m["key"]] for m in ordered], profile, columns)
        for m, v in zip(ordered, values):
            plan["members"].append({"key": m["key"], "finding": cands[m["key"]]["finding"], "cand": cands[m["key"]],
                                    "params": own_values(v, pinned, g["id"]), "heavy_params": own_values(v, pinned, g["id"], heavy=True)})
        merged: dict = {}
        for m in plan["members"]:
            for k, v in m["params"].items():
                merged.setdefault(k, v)
        plan["variants"] = mechanical(plan, g, cfg) + [{"kind": "combined", "rule": "agent", **v, "source": "agent", "params": merged} for v in g.get("agent_variants") or [] if v.get("sql")]
        if not plan["variants"]:
            # nothing to measure against: the group is not loaded or run (its fixtures would only take row numbers)
            plan["skip"] = "group_variants_not_asked"
            plans.append(plan)
            continue
        for t, f in group_fixtures(plan, profile, cfg):
            table = next(x for x in profile["tables"] if x["name"] == t)
            table.setdefault("fixtures", []).append(f)
        plans.append(plan)
    return profile, plans


# --------------------------------------------------------------------------- mechanical variants

AGG_NAME = re.compile(r"^\s*([A-Za-z_]\w*)\s*\(")


def _calls(text: str) -> tuple[str, list[str]] | None:
    """`name(a)(b)` -> (name, ["a", "b"]): the argument groups of a (parametric) function call."""
    m = AGG_NAME.match(text)
    if not m:
        return None
    groups, i, depth, start = [], m.end() - 1, 0, None
    quote = None
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote and text[i - 1] != "\\":
                quote = None
        elif ch in "'\"`":
            quote = ch
        elif ch == "(":
            if depth == 0:
                start = i + 1
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                groups.append(text[start:i])
                rest = text[i + 1:].lstrip()
                if not rest.startswith("("):
                    if rest:
                        return None
                    return m.group(1), groups
        i += 1
    return None


def _split_args(text: str) -> list[str]:
    out, depth, cur, quote = [], 0, "", None
    for i, ch in enumerate(text):
        if quote:
            cur += ch
            if ch == quote and text[i - 1] != "\\":
                quote = None
            continue
        if ch in "'\"`":
            quote = ch
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
            continue
        cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


def conditional(agg, cond: str, dialect: str):
    """An aggregate computed only over the rows of `cond`: ClickHouse's -If combinator, FILTER elsewhere."""
    text = agg.sql(dialect=dialect)
    if dialect != "clickhouse":
        return sqlglot.parse_one(f"{text} FILTER (WHERE {cond})", read=dialect)
    got = _calls(text)
    if got is None:
        raise ValueError("aggregate not understood")
    name, groups = got
    if re.search(r"\bDISTINCT\b", groups[-1], re.I):
        raise ValueError("DISTINCT inside an aggregate")
    if name.lower() == "count" and groups[-1].strip() in ("", "*"):
        new = f"countIf({cond})"
    elif name.endswith("If"):
        args = _split_args(groups[-1])
        args[-1] = f"({args[-1]}) AND ({cond})"
        new = name + "".join(f"({g})" for g in groups[:-1]) + f"({', '.join(args)})"
    else:
        new = name + "If" + "".join(f"({g})" for g in groups[:-1]) + f"({groups[-1]}, {cond})"
    return sqlglot.parse_one(new, read=dialect)


def _simple(sql: str, dialect: str) -> dict | None:
    """A single-table aggregate select that rules can combine: its parts, or None (why it is not is not needed)."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except Exception:       # a statement the parser does not take is the agent's
        return None
    if not isinstance(tree, exp.Select) or tree.args.get("with_") or tree.args.get("with") or tree.args.get("joins") or tree.args.get("distinct"):
        return None
    src = (tree.args.get("from_") or tree.args.get("from"))
    if src is None:
        return None
    t = src.this
    final = isinstance(t, exp.Final)
    base = t.this if final else t
    if not isinstance(base, exp.Table) or not base.name:
        return None
    if any(True for _ in tree.find_all(exp.Window)) or any(isinstance(s, exp.Select) for s in tree.find_all(exp.Select) if s is not tree):
        return None
    if any(isinstance(f, exp.Anonymous) and f.name.lower() in ("arrayjoin",) for f in tree.find_all(exp.Anonymous)) or tree.find(exp.Explode):
        return None
    limit = tree.args.get("limit")
    if limit is not None and limit.args.get("expressions"):
        return None             # LIMIT n BY
    group = tree.args.get("group")
    aggregate = bool(group) or any(e.find(exp.AggFunc) for e in tree.expressions)
    if not aggregate:
        return None
    if group is not None and (group.args.get("grouping_sets") or group.args.get("rollup") or group.args.get("cube") or group.args.get("totals")):
        return None
    items, aliases = [], {}
    for i, e in enumerate(tree.expressions):
        alias = e.alias_or_name if isinstance(e, exp.Alias) else (e.name if isinstance(e, exp.Column) else f"c{i}")
        body = e.this if isinstance(e, exp.Alias) else e
        items.append((alias, body))
        aliases[alias] = body
    def resolved(node, own: str = ""):
        """`node` with references to the select's aliases replaced by their expressions (ClickHouse resolves an alias
        before a column of that name): in the combined statement the aliases are renamed."""
        node = node.copy()
        for c in list(node.find_all(exp.Column)):
            if not c.table and c.name in aliases and c.name != own:
                body = aliases[c.name]
                if isinstance(body, exp.Column) and body.name == c.name:
                    continue
                if c is node:
                    return body.copy()
                c.replace(body.copy())
        return node

    items = [(alias, resolved(body, alias)) for alias, body in items]
    keys = [resolved(k) for k in (group.expressions if group is not None else [])]
    out_names = {a for a, _ in items}

    def only_aliases(node) -> bool:
        return node is None or (not node.find(exp.AggFunc) and all(c.name in out_names and not c.table for c in node.find_all(exp.Column)))

    having = tree.args.get("having")
    order = tree.args.get("order")
    if not only_aliases(having.this if having is not None else None):
        return None
    if order is not None and not all(only_aliases(o) for o in order.expressions):
        return None
    where = tree.args.get("where")
    prewhere = tree.args.get("prewhere")
    from .sqlinfo import conjuncts
    return {"tree": tree, "table": base.sql(dialect=dialect), "final": final, "from_sql": t.sql(dialect=dialect),
            "keys": keys, "items": items, "having": having.this.sql(dialect=dialect) if having is not None else "",
            "order_by": ", ".join(o.sql(dialect=dialect) for o in order.expressions) if order is not None else "",
            "limit": limit.sql(dialect=dialect).split(None, 1)[1] if limit is not None else "",
            "offset": tree.args.get("offset").sql(dialect=dialect) if tree.args.get("offset") is not None else "",
            "prewhere": [resolved(c).sql(dialect=dialect) for c in conjuncts(prewhere)],
            "where": [resolved(c).sql(dialect=dialect) for c in conjuncts(where)],
            "settings": " ".join(s.sql(dialect=dialect) for s in tree.args.get("settings") or [])}


def _renamed(sql: str, params: dict, names: dict[tuple, str]) -> tuple[str, dict]:
    """The statement with each `{name:Type}` renamed to the group's name for its (type, value): two members that use the
    same value use the same parameter, so their predicates compare as text."""
    used = {}

    def one(m: re.Match) -> str:
        name, typ = m.group(1), m.group(2).strip()
        if name not in params:
            return m.group(0)
        key = (typ, json.dumps(params[name], sort_keys=True, default=str))
        if key not in names:
            names[key] = f"g{len(names)}"
        used[names[key]] = params[name]
        return "{" + names[key] + ":" + typ + "}"
    return PARAM.sub(one, sql), used


PROTECTED = re.compile(r"codecopp__(\w+?)__([A-Za-z0-9_]+?)__codecopp")


def _protect(sql: str, dialect: str) -> str:
    """`{name:type}` as an identifier the parser keeps (only ClickHouse's parser knows the parameter form)."""
    if dialect == "clickhouse":
        return sql
    # a list type keeps its `[]` (as `_qarr`): `{ids:text[]}` came back as `{ids:text__}` and the server refused it
    return PARAM.sub(lambda m: f"codecopp__{m.group(1)}__{re.sub(r'[^A-Za-z0-9_]', '_', m.group(2).strip().replace('[]', '_qarr'))}__codecopp", sql)


def _unprotect(text: str) -> str:
    return PROTECTED.sub(lambda m: "{" + m.group(1) + ":" + m.group(2).replace("_qarr", "[]") + "}", text or "")


def _unprotect_variant(v: dict, dialect: str) -> dict:
    if dialect == "clickhouse":
        return v
    v["sql"] = _unprotect(v["sql"])
    for d in v["members"]:
        der = d["derive"]
        for k, val in list(der.items()):
            der[k] = [_unprotect(x) for x in val] if isinstance(val, list) else _unprotect(val)
    return v


def mechanical(plan: dict, group: dict, cfg: dict) -> list[dict]:
    """Variants rules can write: combined aggregates over the shared scan, and a CTE read twice materialized once."""
    dialect = _dialect(plan["engine"])
    out = []
    if group["kind"] == "repeated_read":
        if cfg["materialize_cte"]:
            v = materialize_once(plan, group, dialect)
            if v:
                out.append(v)
        return out
    names: dict[tuple, str] = {}
    parsed = []
    for m in plan["members"]:
        sql, used = _renamed(m["cand"]["baseline_sql"], m["params"], names)
        info = _simple(_protect(sql, dialect), dialect)
        if info:
            parsed.append((m, info, used))
    # members that share FROM (table and FINAL), PREWHERE and SETTINGS combine
    buckets: dict[tuple, list] = {}
    for m, info, used in parsed:
        buckets.setdefault((info["from_sql"], tuple(info["prewhere"]), info["settings"]), []).append((m, info, used))
    for (from_sql, prewhere, settings), ms in buckets.items():
        ms = ms[: cfg["max_members_per_variant"]]
        if len(ms) < 2:
            continue
        try:
            v = combine(ms, from_sql, list(prewhere), settings, dialect, cfg)
        except ValueError:
            v = None
        if v:
            out.append(_unprotect_variant(v, dialect))
    return out


def combine(ms: list, from_sql: str, prewhere: list[str], settings: str, dialect: str, cfg: dict) -> dict | None:
    common = [c for c in ms[0][1]["where"] if all(c in info["where"] for _, info, _ in ms[1:])]
    own = [[c for c in info["where"] if c not in common] for _, info, _ in ms]
    key_sets = [tuple(sorted(k.sql(dialect=dialect) for k in info["keys"])) for _, info, _ in ms]
    same_keys = len(set(key_sets)) == 1
    if not same_keys and not cfg["grouping_sets"]:
        return None
    conds = [" AND ".join(f"({c})" for c in o) for o in own]
    any_own = any(conds)
    if any_own and not all(conds):
        # a member without a filter of its own reads every row of the common filter: its aggregates stay plain, the
        # others' become conditional, and the WHERE is the common filter alone
        pass
    if not common and any_own and not all(conds):
        return None
    all_keys: list[str] = []
    for ks in key_sets:
        for k in ks:
            if k not in all_keys:
                all_keys.append(k)
    select, members = [], []
    for i, ((m, info, used), cond) in enumerate(zip(ms, conds)):
        cols = []
        for j, (alias, body) in enumerate(info["items"]):
            e = body.copy()
            if cond:
                for agg in list(e.find_all(exp.AggFunc)):
                    if agg.find_ancestor(exp.AggFunc) is not None:
                        continue
                    new = conditional(agg, cond, dialect)
                    if agg is e:
                        e = new
                    else:
                        agg.replace(new)
            select.append(f"{e.sql(dialect=dialect)} AS m{i}_c{j}")
            cols.append(f"m{i}_c{j} AS {_quote(alias, dialect)}")
        where = []
        if cond and (info["keys"] or not same_keys):
            select.append((f"countIf({cond})" if dialect == "clickhouse" else f"count(*) FILTER (WHERE {cond})") + f" AS m{i}_n")
            where.append(f"m{i}_n > 0")
        if not same_keys:
            mask = 0
            for b, k in enumerate(all_keys):
                if k not in key_sets[i]:
                    mask |= 1 << (len(all_keys) - 1 - b)
            where.append(f"codecop_set = {mask}")
        members.append({"key": m["key"], "finding": m["finding"],
                        "derive": {"select": cols, "where": " AND ".join(where), "having": info["having"], "order_by": info["order_by"],
                                   "limit": info["limit"], "offset": info["offset"]}})
    if not same_keys:
        select.append(f"grouping({', '.join(all_keys)}) AS codecop_set")
    sql = f"SELECT {', '.join(select)} FROM {from_sql}"
    if prewhere:
        sql += " PREWHERE " + " AND ".join(prewhere)
    filters = list(common)
    if any_own and all(conds):
        filters.append("(" + " OR ".join(f"({c})" for c in conds) + ")")
    if filters:
        sql += " WHERE " + " AND ".join(filters)
    if all_keys:
        if same_keys:
            sql += " GROUP BY " + ", ".join(all_keys)
        else:
            sets_once = list(dict.fromkeys(key_sets))      # a set listed twice would give each of its rows twice
            sql += " GROUP BY GROUPING SETS (" + ", ".join("(" + ", ".join(ks) + ")" for ks in sets_once) + ")"
    sets = settings
    if not same_keys and dialect == "clickhouse":
        sets = ", ".join(x for x in (settings.removeprefix("SETTINGS ").strip(), "force_grouping_standard_compatibility = 1") if x)
        sets = "SETTINGS " + sets
    if sets:
        sql += " " + sets
    rule = ("grouping_sets" if not same_keys else "conditional_aggregates" if any_own
            else "merged_group_by" if all_keys else "one_select_all_aggregates")
    params = {}
    for _, _, used in ms:
        params.update(used)
    return {"kind": "combined", "rule": rule, "source": "mechanical", "sql": sql, "setup": [], "cleanup": [], "params": params,
            "members": members, "replaces": [m["key"] for m, _, _ in ms],
            "change": {"grouping_sets": "one scan, GROUPING SETS for the different keys, conditional aggregates",
                       "conditional_aggregates": "one scan, each member's own filter as a conditional aggregate",
                       "merged_group_by": "one scan, the members' aggregates in one GROUP BY",
                       "one_select_all_aggregates": "one scan, the members' aggregates in one SELECT"}[rule]}


def _quote(name: str, dialect: str) -> str:
    if re.fullmatch(r"[A-Za-z_]\w*", name):
        return name
    q = "`" if dialect == "clickhouse" else '"'
    return q + name.replace(q, q + q) + q


def materialize_once(plan: dict, group: dict, dialect: str) -> dict | None:
    """A CTE (or a subquery written out again) read several times, computed once: on ClickHouse into a table the
    statement then reads (ClickHouse evaluates a CTE per reference), on PostgreSQL as a MATERIALIZED CTE."""
    m = plan["members"][0]
    sql, used = _renamed(m["cand"]["baseline_sql"], m["params"], {})
    try:
        tree = sqlglot.parse_one(_protect(sql, dialect), read=dialect)
    except Exception:       # not parsed: the agent's
        return None
    rep = group.get("repeated") or {}
    tag = hashlib.sha1(group["fingerprint"].encode()).hexdigest()[:8]
    if rep.get("what") == "cte":
        ctes = {c.alias_or_name: c for c in tree.find_all(exp.CTE)}
        target = ctes.get(rep.get("name"))
        if target is None:
            return None
        if dialect == "postgres":
            target.set("materialized", True)
            return _identity_variant(plan, m, tree.sql(dialect=dialect), [], [], used, "materialize_once",
                                     f"the CTE {rep['name']} as MATERIALIZED: computed once")
        # the CTE's body with the CTEs it reads, into a table of its own; the statement reads the table
        needed, todo = [], [target]
        while todo:
            c = todo.pop()
            for t in c.this.find_all(exp.Table):
                if t.name in ctes and not t.db and ctes[t.name] not in needed and ctes[t.name] is not target:
                    needed.append(ctes[t.name])
                    todo.append(ctes[t.name])
        name = f"codecop_once_{tag}"
        body = target.this.sql(dialect=dialect)
        if needed:
            order = [c for c in tree.find_all(exp.CTE) if c in needed]
            body = "WITH " + ", ".join(c.sql(dialect=dialect) for c in order) + " " + body
        for t in list(tree.find_all(exp.Table)):
            if t.name == rep["name"] and not t.db:
                t.replace(exp.Table(this=exp.to_identifier(name), alias=t.args.get("alias") or exp.TableAlias(this=exp.to_identifier(rep["name"]))))
        target.pop()
        withs = tree.args.get("with_") or tree.args.get("with")
        if withs is not None and not withs.expressions:
            tree.set("with_", None)
            tree.set("with", None)
        setup = [f"CREATE TABLE {name} ENGINE = Memory AS {body}"]
        return _identity_variant(plan, m, tree.sql(dialect=dialect), setup, [f"DROP TABLE IF EXISTS {name}"], used, "materialize_once",
                                 f"the CTE {rep['name']} computed once into a temporary table, then read")
    if rep.get("what") == "subquery":
        from .sqlinfo import normalized_predicate
        subs = {}
        for sq in tree.find_all(exp.Subquery):
            if isinstance(sq.this, (exp.Select, exp.Union)) and sq.this.find(exp.Table):
                subs.setdefault(normalized_predicate(sq.this, dialect), []).append(sq)
        twice = [v for v in subs.values() if len(v) >= 2]
        if not twice:
            return None
        nodes = twice[0]
        body = nodes[0].this.sql(dialect=dialect)
        name = f"codecop_once_{tag}"
        if any(n.this.sql(dialect=dialect) != body for n in nodes):
            return None         # the same shape with other values: not the same rows
        for n in nodes:
            n.this.replace(sqlglot.parse_one(f"SELECT * FROM {name}", read=dialect))
        if dialect == "postgres":
            text = f"WITH {name} AS MATERIALIZED ({body}) " + tree.sql(dialect=dialect)
            return _identity_variant(plan, m, text, [], [], used, "materialize_once", "the repeated subquery as one MATERIALIZED CTE")
        return _identity_variant(plan, m, tree.sql(dialect=dialect), [f"CREATE TABLE {name} ENGINE = Memory AS {body}"],
                                 [f"DROP TABLE IF EXISTS {name}"], used, "materialize_once",
                                 "the repeated subquery computed once into a temporary table, then read")
    return None


def _identity_variant(plan, m, sql, setup, cleanup, used, rule, change) -> dict:
    sql, setup = _unprotect(sql), [_unprotect(x) for x in setup]
    return {"kind": "combined", "rule": rule, "source": "mechanical", "sql": sql, "setup": setup, "cleanup": cleanup, "params": used,
            "members": [{"key": m["key"], "finding": m["finding"], "derive": {"select": ["*"], "where": "", "having": "", "order_by": "",
                                                                              "limit": "", "offset": ""}}],
            "replaces": [m["key"]], "change": change}


# --------------------------------------------------------------------------- running

def derived_sql(variant: dict, derive: dict) -> str:
    sel = ", ".join(derive.get("select") or ["*"])
    sql = f"SELECT {sel} FROM ({variant['sql']}) AS codecop_g"
    if derive.get("where"):
        sql += f" WHERE {derive['where']}"
    if derive.get("having") or derive.get("order_by") or derive.get("limit"):
        sql = f"SELECT * FROM ({sql}) AS codecop_m"
        if derive.get("having"):
            sql += f" WHERE {derive['having']}"
        if derive.get("order_by"):
            sql += f" ORDER BY {derive['order_by']}"
        if derive.get("limit"):
            sql += f" LIMIT {derive['limit']}"
        if derive.get("offset"):
            sql += f" {derive['offset']}"
    return sql


def run_logged(sb, sql: str, params: dict) -> Measurement:
    """A setup statement of a variant (CREATE TABLE ... AS SELECT), measured from the server's query log (ClickHouse);
    elsewhere only run."""
    m = Measurement(ok=False)
    if getattr(sb, "engine", "") != "clickhouse":
        try:
            sb.execute(sql, params)
            m.ok = True
        except QueryError as e:
            m.error = str(e)
        return m
    tag = f"codecop-g-{uuid.uuid4().hex[:12]}"
    try:
        sb._http(sb.frozen(sql), params, {"query_id": tag, "log_queries": 1, **getattr(sb, "query_limits", {})})
        sb._http("SYSTEM FLUSH LOGS")
        rows = sb.rows("SELECT read_rows, read_bytes, memory_usage, query_duration_ms, ProfileEvents['SelectedParts'] AS parts, "
                       "ProfileEvents['SelectedMarks'] AS marks FROM system.query_log WHERE type = 'QueryFinish' AND query_id = {q:String}",
                       {"q": tag})
        if rows:
            r = rows[0]
            m.read_rows, m.read_bytes, m.memory_bytes = int(r["read_rows"]), int(r["read_bytes"]), int(r["memory_usage"])
            m.duration_ms = float(r["query_duration_ms"])
            m.selected_parts, m.selected_marks = int(r["parts"]), int(r["marks"])
        m.ok = True
    except QueryError as e:
        m.error = str(e)
    return m


def total(ms: list[Measurement]) -> Measurement:
    out = Measurement(ok=all(m.ok for m in ms))
    out.error = "; ".join(m.error for m in ms if m.error)[:600]
    for m in ms:
        out.read_rows += m.read_rows
        out.read_bytes += m.read_bytes
        out.result_rows += m.result_rows
        out.selected_parts += m.selected_parts
        out.selected_marks += m.selected_marks
        out.total_marks += m.total_marks
        out.duration_ms += m.duration_ms
        out.memory_bytes = max(out.memory_bytes, m.memory_bytes)
    return out


MEASURED = ("read_rows", "read_bytes", "memory_bytes", "selected_parts", "selected_marks", "result_rows", "duration_ms")


def _numbers(m: Measurement) -> dict:
    return {"ok": m.ok, **{k: getattr(m, k) for k in MEASURED}, **({"error": m.error[:300]} if m.error else {})}


def _rows(sb, sql: str, params: dict) -> int:
    got = sb.rows(f"SELECT count(*) AS n FROM ({sb.frozen(sql)}) AS codecop_c", params)
    return int((got[0] if got else {}).get("n") or 0)


def run_variant(sb, plan: dict, variant: dict, which: str, base: dict[str, Measurement], runs: int) -> dict:
    """One variant on one run (typical or heavy): measured, and each member it replaces compared."""
    key = "heavy_params" if which == "heavy" else "params"
    members = {m["key"]: m for m in plan["members"]}
    # the variant's own parameters: the mechanical ones were named per value of the typical run; on the heavy run the
    # same names take the heavy values of the same parameters
    vparams = dict(variant.get("params") or {})
    if which == "heavy":
        vparams = heavy_values(vparams, plan["id"])
    setup_ms, rec = [], {"run": which, "members": []}
    try:
        for s in variant.get("setup") or []:
            got = run_logged(sb, s, vparams)
            setup_ms.append(got)
            if not got.ok:
                raise QueryError(got.error)
        main = sb.measure(variant["sql"], vparams, runs)
        allm = setup_ms + [main]
        rec["measurement"] = _numbers(total(allm))
        rec["statements"] = len(allm)
        matches = []
        for d in variant["members"]:
            mem = members.get(d["key"])
            if mem is None or d["key"] not in base:
                continue
            own = base[d["key"]]
            p = {**mem[key], **vparams}
            dsql = derived_sql(variant, d["derive"])
            compare = bench_mod.Comparison(sb, {"baseline_sql": mem["cand"]["baseline_sql"]}, own, p)
            dm = Measurement(ok=False)
            try:
                dm.result_hash = sb.result_hash(dsql, p)
                dm.result_rows = _rows(sb, dsql, p)
                dm.ok = True
            except QueryError as e:
                dm.error = str(e)
            pending = compare.with_setup({"sql": dsql, "same_results": True}, dm)
            match, compared = compare.settle({"sql": dsql, "same_results": True}, dm, pending) if dm.ok else (None, dm.error[:200])
            if dm.ok and match is not False and own.result_rows == 0 and dm.result_rows == 0:
                match, compared = None, "the member returned no rows on this run: nothing to compare"
            matches.append(match)
            rec["members"].append({"key": d["key"], "finding": mem["finding"], "results_match": match, "compared": compared,
                                   "member_rows": own.result_rows, "derived_rows": dm.result_rows if dm.ok else None,
                                   **({"error": dm.error[:300]} if not dm.ok else {})})
        rec["all_match"] = False if False in matches else (None if None in matches or not matches else True)
    except QueryError as e:
        rec["measurement"] = {"ok": False, "error": str(e)[:300]}
        rec["all_match"] = None
    finally:
        for s in variant.get("cleanup") or []:
            try:
                sb.execute(s)
            except QueryError:
                pass
    return rec


def run_plan(sb, plan: dict, runs: int, log=lambda msg: None, tables: list[dict] | None = None) -> dict:
    """The group's baseline and every variant, on the typical and the heavy run."""
    started = time.monotonic()
    out = {"id": plan["id"], "fingerprint": plan["fingerprint"], "runs": {}, "variants": []}
    if plan.get("skip"):
        out["skip"] = plan["skip"]
        return out
    bad = [t for t in tables or [] if not t.get("ok") and any(t["name"] in (m["cand"].get("tables") or []) for m in plan["members"])]
    if bad:
        out["skip"] = "sandbox_table_not_loaded"
        out["tables_not_built"] = [t["name"] for t in bad]
        return out
    bases: dict[str, dict[str, Measurement]] = {}
    for which, key in (("typical", "params"), ("heavy", "heavy_params")):
        per = {m["key"]: sb.measure(m["cand"]["baseline_sql"], m[key], runs) for m in plan["members"]}
        bases[which] = per
        out["runs"][which] = {"members": [{"key": k, "finding": next(m["finding"] for m in plan["members"] if m["key"] == k), **_numbers(v)}
                                          for k, v in per.items()], "total": _numbers(total(list(per.values())))}
    pages = getattr(sb, "pages_decide", False)
    for i, v in enumerate(plan.get("variants") or []):
        rec = {"index": i, "rule": v.get("rule"), "source": v.get("source"), "change": v.get("change"), "replaces": v.get("replaces"),
               "statements_before": len(v.get("replaces") or []), "statements_after": 1 + len(v.get("setup") or [])}
        said = {}
        for which in ("typical", "heavy"):
            r = run_variant(sb, plan, v, which, bases[which], runs)
            rec[which] = r
            replaced = [bases[which][k] for k in v.get("replaces") or [] if k in bases[which]]
            base = total(replaced)
            var = Measurement(ok=bool((r.get("measurement") or {}).get("ok")), error=(r.get("measurement") or {}).get("error", ""))
            for k in MEASURED:
                if k in (r.get("measurement") or {}):
                    setattr(var, k, r["measurement"][k])
            rec[which]["baseline"] = _numbers(base)
            match = r.get("all_match")
            why = "" if match is not None else next((x["compared"] for x in r.get("members") or [] if x.get("results_match") is None), "not compared")
            verdict, reason = bench_mod.verdict(base, var, True, False, sb.floor_bytes, sb.floor_rows, match=match, why=why, pages_decide=pages)
            rec[which]["verdict"], rec[which]["reason"] = verdict, reason
            said[which] = (verdict, reason)
        rec["verdict"], rec["reason"] = bench_mod.combined_verdict(said["typical"], said["heavy"])
        rec["members_reproduced"] = _reproduced(rec)
        if getattr(sb, "resource_cfg", None) and rec["verdict"] in ("win", "mixed"):
            # CPU and memory of the members it replaces against the combined statement, as a candidate's variant has them
            from . import resources as resources_mod
            if v.get("setup"):
                rec["resources"] = {"measured": False, "why": "setup_statements"}
            else:
                members = {m["key"]: m for m in plan["members"]}
                before = [(members[k]["cand"]["baseline_sql"], members[k]["params"]) for k in v.get("replaces") or [] if k in members]
                try:
                    rec["resources"] = resources_mod.many_vs_one(sb, before, [(v["sql"], dict(v.get("params") or {}))],
                                                                 rec["typical"]["baseline"], rec["typical"].get("measurement") or {})
                except QueryError as e:
                    rec["resources"] = {"measured": False, "why": "server_error", "error": str(e)[:200]}
        out["variants"].append(rec)
        log(f"group {plan['id']} variant {i + 1} ({v.get('rule')}): {rec['verdict']}: {rec['reason'][:200]}")
    out["seconds"] = round(time.monotonic() - started, 1)
    return out


def _reproduced(rec: dict) -> dict:
    """Per member: reproduced on both runs (True), on neither (False), or not shown (None)."""
    out = {}
    for which in ("typical", "heavy"):
        for x in (rec.get(which) or {}).get("members") or []:
            prev = out.get(x["key"], True)
            cur = x.get("results_match")
            out[x["key"]] = False if (prev is False or cur is False) else (None if (prev is None or cur is None) else True)
    return out


def run_all(sb, plans: list[dict], runs: int, log=lambda msg: None, tables: list[dict] | None = None) -> list[dict]:
    from .engines.base import SandboxError
    out = []
    for plan in plans:
        try:
            out.append(run_plan(sb, plan, runs, log, tables))
        except SandboxError as e:
            why = sb.revive() if hasattr(sb, "revive") else ""
            out.append({"id": plan["id"], "fingerprint": plan["fingerprint"], "skip": "sandbox_could_not_run",
                        "error": f"the sandbox server stopped ({why or e})"[:300]})
        except Exception as e:      # noqa: BLE001 -- one plan CodeCop could not handle is its own result, not the end of the run
            out.append({"id": plan["id"], "fingerprint": plan["fingerprint"],
                        "skip": "sandbox_could_not_run", "error": f"could not be judged: {type(e).__name__}: {e}"[:300]})
    return out


# --------------------------------------------------------------------------- outcome

def outcome(group: dict, result: dict | None, plan: dict | None) -> dict:
    """One of the four states, a reason code and its next step, for one group."""
    def done(state, reason, **evidence):
        return {"state": state, "reason": reason, "next_step": NEXT_STEP[reason], "words": WORDS[reason], **({"evidence": evidence} if evidence else {})}
    if plan is not None and plan.get("skip"):
        out = done("not_judged", plan["skip"], runnable=plan.get("runnable"), members=plan.get("member_count"))
        if plan.get("missing"):
            # what makes the members runnable depends on what is known of them
            out["next_step"] = max(set(plan["missing"]), key=plan["missing"].count)
        return out
    if result is None:
        from .loopbench import engine_reason
        why_engine = engine_reason(group.get("engine") or "", None)
        if why_engine:
            return done("not_judged", why_engine, engine=group.get("engine"))
        if plan is not None and not plan.get("variants"):
            return done("not_judged", "group_variants_not_asked", runnable=plan.get("runnable"))
        return done("not_judged", "bench_not_run")
    if result.get("skip"):
        return done("not_judged", result["skip"])
    vs = result.get("variants") or []
    if not vs:
        return done("not_judged", "group_variants_not_asked", runnable=plan.get("runnable") if plan else None)
    wins = [v for v in vs if v["verdict"] == "win"]
    if wins:
        best = max(wins, key=lambda v: _saved(v))
        return done("fixed", "verified", variant=best["index"], saved_bytes_share=round(_saved(best), 4),
                    replaces=len(best.get("replaces") or []), of=group["member_count"])
    if any(v["verdict"] == "rejected" for v in vs):
        partial = [v for v in vs if any(x is True for x in (v.get("members_reproduced") or {}).values())]
        return done("blocked", "group_member_not_reproduced" if partial else "fix_results_differ")
    if all(v["verdict"] == "failed" for v in vs):
        return done("not_judged", "sandbox_could_not_run")
    if any(v["verdict"] == "mixed" and "not shown" in v["reason"] for v in vs):
        empty = all(((result.get("runs") or {}).get(w) or {}).get("total", {}).get("result_rows", 0) == 0 for w in ("typical", "heavy"))
        return done("not_judged", "parameters_match_no_rows" if empty else "sameness_not_shown")
    if any("already reads little" in v["reason"] for v in vs):
        return done("nothing_to_gain", "already_cheap_measured")
    return done("blocked", "no_variant_reads_less")


def _saved(v: dict) -> float:
    shares = []
    for which in ("typical", "heavy"):
        r = v.get(which) or {}
        b, m = (r.get("baseline") or {}).get("read_bytes") or 0, (r.get("measurement") or {}).get("read_bytes") or 0
        if b:
            shares.append(1 - m / b)
    return min(shares) if shares else 0.0


# --------------------------------------------------------------------------- the stage

def after_scale(groups_doc: dict, plans: list[dict], runs: int, log):
    """The hook bench.run calls at each scale, with the sandbox and its loaded tables: the groups' results."""
    done: dict[float, set[str]] = {}

    def hook(sb, tables, profile, fraction, findings=None):
        """`findings`: the candidates of the load group whose tables are loaded now (bench.run loads tables in groups;
        None: everything is loaded). A plan runs in the call where all its members are loaded. A scan group's members
        share its table, so they are never split; one that still is (members over two load groups) is not run and
        says so, rather than being measured on tables that are gone. Each plan is reported once per scale."""
        if not plans:
            return None
        seen = done.setdefault(fraction, set())
        todo, out = [], []
        for p in plans:
            if p["id"] in seen:
                continue
            mine = {m["finding"] for m in p.get("members") or []}
            if findings is None or mine <= set(findings):     # a skipped plan (no members) goes with the first call
                todo.append(p)
            elif mine & set(findings):
                out.append({"id": p["id"], "fingerprint": p["fingerprint"], "skip": "sandbox_table_not_loaded",
                            "error": "the group's members were loaded in different table groups, so it cannot run as one unit "
                                     "(group_loads = false under [bench] loads every table together)",
                            "tables_not_built": sorted({t for m in p["members"] for t in m["cand"].get("tables") or []})})
            else:
                continue
            seen.add(p["id"])
        if todo:
            log(f"{sum(1 for p in todo if not p.get('skip'))} scan group(s) benchmarked as units")
        return out + run_all(sb, todo, runs, log, tables)
    # the members of each plan: bench.run keeps them in one load group when it splits a group to fit the memory
    hook.together = [{m["finding"] for m in p.get("members") or []} for p in plans if p.get("members")]
    return hook


def results_into(groups_doc: dict, plans: list[dict], bench_result: dict) -> dict:
    """groups.json with the variants, the largest scale's results and every group's outcome."""
    plans_by = {p["id"]: p for p in plans}
    scales = bench_result.get("scales") or []
    last = next((s.get("groups") for s in reversed(scales) if s.get("groups") is not None), None) or []
    by_id = {r["id"]: r for r in last}
    for g in groups_doc.get("groups") or []:
        plan = plans_by.get(g["id"])
        if plan is not None:
            g["variants"] = [public_variant(v) for v in plan.get("variants") or []]
            g["runnable_members"] = plan.get("runnable")
        r = by_id.get(g["id"])
        if r is not None:
            g["result"] = r
        g["outcome"] = outcome(g, r, plan)
    groups_doc["outcomes"] = summarize(groups_doc)
    groups_doc["bench_generated_at"] = bench_result.get("generated_at")
    return groups_doc


def public_variant(v: dict) -> dict:
    return {k: v[k] for k in ("kind", "rule", "source", "sql", "setup", "cleanup", "members", "replaces", "change") if k in v}


def summarize(groups_doc: dict) -> dict:
    states = {s: 0 for s in REASONS}
    reasons: dict[str, int] = {}
    for g in groups_doc.get("groups") or []:
        o = g.get("outcome")
        if o:
            states[o["state"]] += 1
            reasons[o["reason"]] = reasons.get(o["reason"], 0) + 1
    return {"states": states, "reasons": reasons}


# --------------------------------------------------------------------------- the paid step (never run here)

def needs_agent(groups_doc: dict) -> list[dict]:
    """Groups no rule combined (or whose rule did not win) whose members can run: what the agent would be asked."""
    out = []
    for g in groups_doc.get("groups") or []:
        o = g.get("outcome") or {}
        if g.get("agent_asked"):
            continue
        if o.get("reason") in ("group_variants_not_asked", "no_variant_reads_less", "fix_results_differ", "group_member_not_reproduced") \
                and (g.get("runnable_members") or 0) >= (1 if g["kind"] == "repeated_read" else 2):
            out.append(g)
    return out


def estimate(groups_doc: dict, settings: dict | None = None) -> dict:
    cfg = settings_of(settings)
    todo = needs_agent(groups_doc)
    n = sum(int(g.get("runnable_members") or 0) for g in todo)
    return {"groups": len(todo), "members": n, "cost_low_usd": round(n * cfg["agent_cost_per_member_usd_low"], 2),
            "cost_high_usd": round(n * cfg["agent_cost_per_member_usd_high"], 2), "ids": [g["id"] for g in todo]}


def prompt(groups_doc: dict, rank: dict, engine: str, version: str, settings: dict | None = None, only: list[str] | None = None) -> str:
    """The paid step's prompt: for each group, its members as they run, and the request for one combined statement (or
    fewer statements) with the derivation of every member's rows from its output."""
    cfg = settings_of(settings)
    from . import engines
    parts = []
    for g in needs_agent(groups_doc):
        if only and g["id"] not in only:
            continue
        cands = candidates_of(g, rank.get("candidates") or [])
        lines = [f"### {g['id']} ({g['kind']}): table {g['table']}; shared filter: "
                 + (", ".join(p["text"] for p in g.get("shared_filter") or []) or "(one statement)")]
        for m in g["members"]:
            c = cands.get(m["key"])
            if c is None:
                continue
            place = f"{m.get('file')}:{m.get('line')}" if m.get("file") else "no place in code"
            lines.append(f"member {m['key']} ({c['finding']}, {place}, runs {((m.get('measured') or {}).get('executions')) or '?'}):\n"
                         f"```sql\n{for_prompt(c['baseline_sql'], cfg['agent_max_sql_chars'], 'groupbench.agent_max_sql_chars')}\n```")
        parts.append("\n\n".join(lines))
    eng = engines.get(engine).label if engine else engine
    return (f"You are combining database statements that run together, for an automated benchmark on {eng} {version}. Each group below lists "
            "statements one job cycle or one page sends, which scan the same table under the same filter. Propose one statement (or fewer "
            "statements) that reads the shared rows once and from whose result every member's rows can be derived.\n\n"
            "## Rules\n- Keep every parameter (`{name:Type}`) with its name and type.\n- For every member you replace, give `derive`: `select` (a list of "
            "expressions over the combined result's columns, each `AS` the member's own column name, in the member's column order), `where` (a filter "
            "on the combined result's columns, for example a grouping key or a presence count), and the member's own `having`, `order_by`, `limit`.\n"
            "- `setup`: statements the combined form needs first (a temporary table), measured too; `cleanup` removes them.\n"
            "- The harness derives each member's rows and compares them with the member's own result. A combination that cannot reproduce a member "
            "is not used: leave that member out of `members`.\n- Use only syntax and functions of this engine and version.\n\n## Groups\n\n"
            + "\n\n".join(parts) + "\n\nReturn JSON: {\"groups\": [{\"id\", \"variants\": [{\"sql\", \"setup\", \"cleanup\", \"change\", "
            "\"members\": [{\"key\", \"derive\": {\"select\", \"where\", \"having\", \"order_by\", \"limit\"}}]}]}]}.")


AGENT_SCHEMA = {
    "type": "object", "required": ["groups"], "additionalProperties": False,
    "properties": {"groups": {"type": "array", "items": {
        "type": "object", "required": ["id", "variants"], "additionalProperties": False,
        "properties": {"id": {"type": "string"}, "variants": {"type": "array", "maxItems": 3, "items": {
            "type": "object", "required": ["sql", "members"], "additionalProperties": False,
            "properties": {"sql": {"type": "string"}, "setup": {"type": "array", "items": {"type": "string"}},
                           "cleanup": {"type": "array", "items": {"type": "string"}}, "change": {"type": "string"},
                           "members": {"type": "array", "items": {
                               "type": "object", "required": ["key", "derive"], "additionalProperties": False,
                               "properties": {"key": {"type": "string"}, "derive": {
                                   "type": "object", "additionalProperties": False,
                                   "properties": {k: ({"type": "array", "items": {"type": "string"}} if k == "select" else {"type": "string"})
                                                  for k in ("select", "where", "having", "order_by", "limit", "offset")}}}}}}}}}}}},
}


PROMPT_REV = "groups-2"     # bumped when the instructions change in a way that changes answers: stored answers are asked again


def prompt_version() -> str:
    from . import verdicts
    return verdicts.prompt_version(PROMPT_REV, json.dumps(AGENT_SCHEMA, sort_keys=True))


def answer_key(g: dict, rank: dict | None, answers) -> str:
    """What a group's answer depends on: its members' statements as they run (else their keys) and its table's definition."""
    cands = candidates_of(g, (rank or {}).get("candidates") or [])
    text = "\n;\n".join(sorted((cands[m["key"]].get("baseline_sql") or m["key"]) if m.get("key") in cands else str(m.get("key"))
                               for m in g.get("members") or []))
    return answers.key("group", f"{g.get('kind')}\n{text}", [g.get("table") or ""], prompt_version())


def sync_answers(groups_doc: dict, rank: dict | None, answers, fresh=False) -> dict:
    """groups.json's answers made to agree with the per-statement answer store: a group answered for its members as they
    run now gets its answer back; one answered for other statements or another definition of its table is asked again;
    an answer only groups.json holds (an earlier CodeCop) is moved into the store once."""
    from .verdicts import wants_fresh
    got = {"restored": 0, "dropped": 0, "migrated": 0}
    for g in groups_doc.get("groups") or []:
        k = answer_key(g, rank, answers)
        rec = answers.get(k, fresh, ref=g.get("id") or "")
        if rec is not None:
            g["agent_variants"] = list((rec.get("answer") or {}).get("variants") or [])
            g["agent_asked"] = True
            g["agent_answer_key"] = k
            got["restored"] += 1
        elif g.get("agent_asked") and (g.get("agent_answer_key") not in (None, k) or wants_fresh(fresh, ref=g.get("id") or "")):
            g.pop("agent_variants", None)
            g.pop("agent_asked", None)
            g.pop("agent_answer_key", None)
            got["dropped"] += 1
        elif g.get("agent_asked"):
            answers.put(k, {"kind": "group", "id": g.get("id"), "answer": {"variants": list(g.get("agent_variants") or [])},
                            "migrated_from": "groups.json"}, save=False)
            g["agent_answer_key"] = k
            got["migrated"] += 1
    if got["migrated"]:
        answers.save()
    return got


def ask_agent(groups_doc: dict, rank: dict, root, runner, *, engine: str, version: str, model: str | None = None,
              max_budget_usd: float | None = None, settings: dict | None = None, only: list[str] | set[str] | None = None,
              concurrency: int = 1, answers=None) -> dict:
    """The paid step: agent calls for the groups no rule combined (or the ones the run's queue chose: `only`),
    agent_groups_per_call groups a call, `concurrency` calls at a time. Changes `groups_doc` in place
    (`agent_variants`, `agent_asked`, the cost ledger) and puts each answer in the per-statement answer store (`answers`).
    A call the budget or the agent's usage limit stopped leaves its groups not asked."""
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from .agent import AgentError, UsageLimitError
    cfg = settings_of(settings)
    todo = [g for g in needs_agent(groups_doc) if not only or g["id"] in set(only)]
    if not todo:
        return {"asked": 0, "with_variants": 0, "cost_usd": 0.0, "calls": 0, "not_asked_budget": 0, "not_asked_limit": 0}
    per = max(int(cfg["agent_groups_per_call"]), 1)
    chunks = [todo[i:i + per] for i in range(0, len(todo), per)]
    ledger = groups_doc.setdefault("agent", {"calls": []})
    lock = threading.Lock()
    stop = threading.Event()
    tot = {"asked": 0, "got": 0, "spent": 0.0, "calls": 0, "budget": 0, "limit": 0}

    def one(chunk: list[dict]) -> None:
        if stop.is_set():
            with lock:
                tot[tot.get("why") or "budget"] += len(chunk)       # not asked: for what stopped the step
            return
        if hasattr(runner, "tell"):
            runner.tell("groups", sum(int(g.get("runnable_members") or 1) for g in chunk))
        ids = [g["id"] for g in chunk]
        try:
            result = runner.run(prompt(groups_doc, rank, engine, version, settings, only=ids), AGENT_SCHEMA, root, model=model,
                                max_budget_usd=max_budget_usd)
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
        by_id = {g["id"]: g for g in chunk}
        with lock:
            for entry in (result.output or {}).get("groups") or []:
                g = by_id.get(entry.get("id"))
                if g is None:
                    continue
                keys = {m["key"] for m in g["members"]}
                vs = []
                for v in entry.get("variants") or []:
                    members = [m for m in v.get("members") or [] if m.get("key") in keys]
                    if v.get("sql") and members:
                        vs.append({"kind": "combined", "rule": "agent", "sql": v["sql"], "setup": list(v.get("setup") or []),
                                   "cleanup": list(v.get("cleanup") or []), "change": (v.get("change") or "")[:120],
                                   "members": [{"key": m["key"], "derive": {k: (m.get("derive") or {}).get(k, [] if k == "select" else "")
                                                                            for k in ("select", "where", "having", "order_by", "limit", "offset")}}
                                               for m in members], "replaces": [m["key"] for m in members]})
                g["agent_variants"] = vs
                tot["got"] += bool(vs)
            for g in chunk:
                g["agent_asked"] = True
                if answers is not None:
                    k = answer_key(g, rank, answers)
                    answers.put(k, {"kind": "group", "id": g["id"], "answer": {"variants": list(g.get("agent_variants") or [])},
                                    "model": getattr(result, "model", "")}, save=False)
                    g["agent_answer_key"] = k
            tot["asked"] += len(chunk)
            tot["calls"] += 1
            tot["spent"] += float(result.cost_usd or 0)
            ledger["calls"].append({"groups": ids, "cost_usd": round(float(result.cost_usd or 0), 6), "model": result.model, "at": now()})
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
    return {"asked": tot["asked"], "with_variants": tot["got"], "cost_usd": round(tot["spent"], 4), "calls": tot["calls"],
            "not_asked_budget": tot["budget"], "not_asked_limit": tot["limit"]}


# --------------------------------------------------------------------------- hand-off

def handoff(g: dict) -> str:
    """For the developer or their coding agent: which call sites to merge into one call, and how each result maps."""
    o = g.get("outcome") or {}
    lines = [f"Scan group {g['id']} ({g['fingerprint']}): {g['member_count']} statement(s) read {g['table']}"
             + (f" under the same filter ({', '.join(p['text'] for p in g.get('shared_filter') or [])})" if g.get("shared_filter") else "")
             + ".", f"State: {STATE_WORDS.get(o.get('state'), '?')}. {o.get('words', '')}."]
    best = None
    if o.get("state") == "fixed":
        best = next((v for v in g.get("variants") or [] if v is not None and (o.get("evidence") or {}).get("variant") is not None
                     and (g.get("variants") or []).index(v) == o["evidence"]["variant"]), None)
    by_key = {m["key"]: m for m in g["members"]}
    if best:
        lines.append("")
        lines.append("This is an application change: the code must call one query instead of " + str(len(best["replaces"])) + ".")
        lines.append("Merge these call sites into one call:")
        for d in best["members"]:
            m = by_key.get(d["key"], {})
            place = f"{m.get('file')}:{m.get('line')} {m.get('symbol') or ''}".strip() if m.get("file") else f"production statement {m.get('hash')} (no place in code)"
            lines.append(f"  - {place}")
        lines.append("")
        lines.append("Run once:")
        for s in best.get("setup") or []:
            lines.append(f"  {s}")
        lines.append(f"  {best['sql']}")
        lines.append("")
        lines.append("Each former call's rows, from that one result:")
        for d in best["members"]:
            m = by_key.get(d["key"], {})
            der = d["derive"]
            how = f"columns {', '.join(der.get('select') or ['*'])}"
            if der.get("where"):
                how += f"; rows where {der['where']}"
            for k, word in (("having", "then keep rows where"), ("order_by", "ordered by"), ("limit", "limit")):
                if der.get(k):
                    how += f"; {word} {der[k]}"
            lines.append(f"  - {m.get('file') or m.get('hash')}:{m.get('line') or ''}: {how}")
        r = (g.get("result") or {}).get("variants") or []
        rec = r[o["evidence"]["variant"]] if o.get("evidence") and o["evidence"]["variant"] < len(r) else None
        if rec:
            lines.append("")
            for which in ("typical", "heavy"):
                x = rec.get(which) or {}
                b, m = x.get("baseline") or {}, x.get("measurement") or {}
                lines.append(f"Measured ({which} run): {b.get('read_bytes', 0):,} bytes read by the separate statements, "
                             f"{m.get('read_bytes', 0):,} by the combined one; every replaced member's rows reproduced.")
    else:
        lines.append(f"Next step: {(_code(o.get('next_step')) or '').replace('_', ' ')}.")
    lines.append("")
    lines.append("Check the change: run the members and the combined statement on the same parameters and compare each member's rows "
                 "(codecop bench does this in its sandbox).")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- upload

UPLOAD_GROUP_KEYS = ("id", "fingerprint", "kind", "table", "engine", "member_count", "roles", "confidence", "notes", "labels", "also_tables")
UPLOAD_MEMBER_KEYS = ("key", "site_ids", "sql_from", "located", "engine", "hash", "file", "line", "symbol", "role", "shared_with")
UPLOAD_MEASURED = ("executions", "read_bytes", "share_of_read_bytes", "window_hours", "bytes_read_per_run", "rows_read_per_run",
                   "rows_returned_per_run", "no_result_share", "shapes", "members_measured")


def _pick(d, keys):
    return {k: d[k] for k in keys if isinstance(d, dict) and k in d}


def for_upload(doc: dict, with_text: bool = True, databases: set[str] | None = None) -> dict:
    """groups.json for the bundle, field by field: ids, places, codes, counts and normalized text (every value `?`, no
    parameter values, tables without their database). `with_text` off ([push] observed_text) drops the combined
    statements' text too. `databases`: the real database's names, removed from every text."""
    from .observed import strip_databases
    from .sqlinfo import _normalize_text

    def clean(text: str) -> str:
        return strip_databases(text, databases) if databases else text
    out = []
    for g in doc.get("groups") or []:
        q = _pick(g, UPLOAD_GROUP_KEYS)
        q["shared_filter"] = [{**_pick(p, ("column", "op", "equality")), "text": clean(p.get("text") or "")} for p in g.get("shared_filter") or []]
        if g.get("repeated"):
            q["repeated"] = _pick(g["repeated"], ("what", "name", "reads", "tables"))
        q["run_together"] = [_pick(r, ("source", "confidence", "kind", "name", "file", "line", "function", "runs_min", "runs_max"))
                             for r in g.get("run_together") or []]
        q["members"] = [{**_pick(m, UPLOAD_MEMBER_KEYS), **({"measured": _pick(m["measured"], UPLOAD_MEASURED)} if m.get("measured") else {})}
                        for m in g.get("members") or []]
        q["measured"] = _pick(g.get("measured"), UPLOAD_MEASURED) if g.get("measured") else None
        q["variants"] = [{**_pick(v, ("rule", "source", "replaces")), "change": clean(str(v.get("change") or ""))[:120],
                          **({"normalized_sql": clean(_normalize_text(re.sub(r"\{\w+\s*:\s*[^{}]+\}", "?", v.get("sql") or "")))} if with_text else {}),
                          "statements_after": 1 + len(v.get("setup") or [])} for v in g.get("variants") or []]
        r = g.get("result") or {}
        q["result"] = {"variants": [{"rule": v.get("rule"), "verdict": v.get("verdict"), "members_reproduced": v.get("members_reproduced"),
                                     **{w: {"baseline": _pick((v.get(w) or {}).get("baseline"), MEASURED),
                                            "measurement": _pick((v.get(w) or {}).get("measurement"), MEASURED),
                                            "verdict": (v.get(w) or {}).get("verdict")} for w in ("typical", "heavy")}}
                                    for v in r.get("variants") or []]} if r else None
        o = g.get("outcome")
        q["outcome"] = _pick(o, ("state", "reason", "next_step")) if o else None
        out.append(q)
    return {"schema_version": doc.get("schema_version", 1), "generated_at": doc.get("generated_at"), "settings": doc.get("settings") or {},
            "window_hours": doc.get("window_hours"), "summary": doc.get("summary") or {}, "outcomes": doc.get("outcomes") or {}, "groups": out}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
