"""A new read run at three sizes by CodeCop itself ("Shown" for its limit), in the sandbox container.

The row's limit detail (limits.specs) says what grows and proposes three sizes, the largest at the expected value. Here
CodeCop runs them itself where it can, instead of asking the agent:

  schema      the statement's tables as the repository defines them (sandbox._candidate: baseline.extend over the
              repository's migrations and DDL, the same pass a scan uses); none found: said, and the agent measures
  data        the table that grows gets the size's rows, generated (datagen through bench.load_tables): every column the
              statement compares with one value (`tenant_id = ?`, `record_kind = 'request'`) holds that value on every
              row, so each row is one the statement reads; a column it groups by gets one value per ROWS_PER_GROUP rows; a
              ClickHouse JSON column gets the paths the statement reads, typed as it casts them. Other tables keep the
              rows their profile gives them
  values      after each load, every value the statement compares with `=`, `IN` or `= ANY` is taken from the rows just
              made (rowvalues.bind): a list gets [prove] sizes_list_len values (a page of ids) the rows hold, so the
              statement returns rows at every size; one that still returns nothing ends the run with the reason
  run         each size loaded, then the statement run (one warm-up, then RUNS runs, one at a time): what it read and used
              (measures_of: rows and bytes read, peak memory, a spill; ClickHouse also the CPU time of its fastest run),
              its fastest run's time, p50 and p95 of the server's own durations, rows returned, its plan's main step
  limit       rules.limit_of on those points: the growth shape from rows and bytes read, the limit where bytes read pass
              [prove] query_read_mb(_hot), memory passes query_memory_mb (unset: 2 GB on ClickHouse, 50 MB on
              PostgreSQL, rules.memory_budget), or time passes its budget (time alone is a
              problem only past twice its budget); the same words as for the agent's own answer otherwise
  bounds      at most [prove] sizes_max_rows rows (else the sizes are scaled down, the largest at that cap, and the limit
              above it is said as "estimated beyond what was run"), [prove] sizes_max_gb on disk and [prove] sizes_max_s
              for the whole run; a size over the statement timeout ends the run there (the limit is below it)

Only the SQL runs, in the engine's container: no code of the repository runs on this machine. When CodeCop cannot run
it (no container runtime, an engine it has no sandbox for, no table definition, the server refuses the statement) the
reason comes back in plain words and the row keeps its ask: the agent measures the sizes (Claimed).
"""

from __future__ import annotations

import copy
import json
import math
import re
import time
from pathlib import Path

from . import rowvalues as RV
from . import rules

ENGINES = ("clickhouse", "postgres")
RUNS = 5
ROWS_PER_GROUP = 20        # rows per value of a column the statement groups by (a session's requests, an order's lines)
DEFAULTS = {"sizes_max_rows": 4_000_000, "sizes_max_gb": 3.0, "sizes_max_s": 420, "sizes_timeout_s": 60, "sizes_list_len": 50,
            "sizes_threads": 4}
WHY = {
    "engine": "CodeCop runs sizes on ClickHouse and PostgreSQL; this statement's engine is {engine}",
    "gap": "the statement is not read whole yet: give it as the app sends it first",
    "nothing": "nothing grows in this read",
    "kind": "what grows here is the length of a list the app passes in ({grows}); CodeCop does not make such lists yet",
}


class Cannot(Exception):
    pass


def settings(st: dict) -> dict:
    return {k: type(v)(st.get(k) if st.get(k) not in (None, "") else v) for k, v in DEFAULTS.items()}


PG_DRIVER = re.compile(r"(?i)\b(psycopg2?|psycopg-binary|asyncpg|pg8000|postgresql\+|\bpg\b\s*[=:]|\"pg\"|node-postgres|sqlx[^\n]*postgres|"
                       r"tokio-postgres|lib/pq|jackc/pgx|org\.postgresql)")


def postgres_too(root: Path) -> bool:
    """Whether the repository's dependency files name a PostgreSQL driver (read as text; never an .env file)."""
    from ..discover import list_files
    try:
        files = list_files(Path(root))
    except Exception:       # noqa: BLE001
        return False
    deps = [f for f in files if re.search(r"(^|/)(pyproject\.toml|requirements[^/]*\.txt|package\.json|Cargo\.toml|go\.mod|"
                                          r"docker-compose[^/]*\.ya?ml|compose[^/]*\.ya?ml|pom\.xml|build\.gradle)$", f)
            and not re.search(r"(^|/)(node_modules|vendor|tests?|examples?)/", f)][:60]
    for f in deps:
        try:
            if PG_DRIVER.search((Path(root) / f).read_text(errors="replace")[:300_000]):
                return True
        except OSError:
            continue
    return False


def plan_sizes(spec: dict, cap: int) -> tuple[list[int], str]:
    """(the sizes to run, a note): the row's three sizes, scaled down so the largest is at most `cap` rows."""
    sizes = [int(s) for s in spec.get("sizes") or rules.LADDERS["rows"] if s and s > 0]
    if not sizes:
        sizes = list(rules.LADDERS["rows"])
    if max(sizes) <= cap:
        return sorted(set(sizes)), ""
    top = rules.nice_size(cap) if rules.nice_size(cap) <= cap else cap
    scaled = sorted({max(1, rules.nice_size(top / 100)), max(2, rules.nice_size(top / 10)), top})
    return scaled, (f"the largest size, {rules.num_words(max(sizes))}, is more than the sandbox holds ({rules.num_words(cap)} rows): "
                    f"CodeCop ran {' / '.join(rules.num_words(s) for s in scaled)} and the limit above that is estimated beyond what was run")


def _eq_columns(sql: str, engine: str, params: dict) -> dict:
    """{column: value} the statement's WHERE (or PREWHERE) compares with one value: a parameter's value or a literal."""
    import sqlglot
    from sqlglot import exp
    out: dict = {}
    # `{p1:uuid}` as the sandbox writes a parameter is no PostgreSQL syntax: read as a marked name, then known again
    marked = RV.PH.sub(lambda m: RV.MARK + m.group(1), sql) if engine != "clickhouse" else sql
    try:
        tree = sqlglot.parse_one(marked, read={"clickhouse": "clickhouse", "postgres": "postgres"}.get(engine, "postgres"))
    except Exception:       # noqa: BLE001 -- unreadable: no column is pinned, the data stays as generated
        return out
    for where in list(tree.find_all(exp.Where)) + list(tree.find_all(exp.PreWhere) if hasattr(exp, "PreWhere") else []):
        for node in where.find_all(exp.EQ):
            col, val = (node.left, node.right) if isinstance(node.left, exp.Column) and not node.left.name.startswith(RV.MARK) \
                else (node.right, node.left)
            if not isinstance(col, exp.Column) or col.name.startswith(RV.MARK):
                continue
            if isinstance(val, exp.Column) and val.name.startswith(RV.MARK):
                if val.name[len(RV.MARK):] in params:
                    out.setdefault(col.name.lower(), params[val.name[len(RV.MARK):]])
            elif isinstance(val, exp.Literal):
                out.setdefault(col.name.lower(), val.this)
            elif isinstance(val, exp.Placeholder):
                name = str(val.this.this if hasattr(val.this, "this") else val.this or "")
                if name in params:
                    out.setdefault(col.name.lower(), params[name])
            elif isinstance(val, exp.Parameter) or isinstance(val, exp.Var):
                key = val.sql().lstrip("$:@")
                if key in params:
                    out.setdefault(col.name.lower(), params[key])
    return out


def _group_paths(sql: str, engine: str) -> list[str]:
    """The expressions the statement groups by, as text: a GROUP BY column, or the expression behind its alias."""
    import sqlglot
    from sqlglot import exp
    try:
        tree = sqlglot.parse_one(RV.PH.sub(lambda m: RV.MARK + m.group(1), sql) if engine != "clickhouse" else sql,
                                 read={"clickhouse": "clickhouse", "postgres": "postgres"}.get(engine, "postgres"))
    except Exception:       # noqa: BLE001
        return []
    aliases = {a.alias.lower(): a.this.sql(dialect=engine) for a in tree.find_all(exp.Alias) if a.alias}
    out = []
    for g in tree.find_all(exp.Group):
        for e in g.expressions:
            text = e.sql(dialect=engine)
            out.append(aliases.get(text.lower(), text))
    return out


JSON_PATH = re.compile(r"(?<![\w.`\"])`?([A-Za-z_]\w*)`?\.((?:[A-Za-z_]\w*)(?:\.[A-Za-z_]\w*)*)(?:\.:\s*(\w+)|\s*::\s*((?:Nullable|Array|LowCardinality)\((?:[^()]|\([^()]*\))*\)|\w+))?")


def json_paths(sql: str, columns: list[str]) -> dict[str, dict[str, str]]:
    """{json column: {path: type}} of the paths the statement reads from each JSON column (`request_json.cost.usd_micros
    ::Nullable(UInt64)` -> {"request_json": {"cost.usd_micros": "number"}}); a path's type is what it is cast to."""
    cols = {c.lower() for c in columns}
    out: dict[str, dict[str, str]] = {}
    for m in JSON_PATH.finditer(sql):
        col = m.group(1).lower()
        if col not in cols:
            continue
        cast = (m.group(3) or m.group(4) or "").lower()
        kind = "array" if "array" in cast else "bool" if "bool" in cast else "number" if re.search(r"int|float|decimal", cast) else "string"
        out.setdefault(col, {})[m.group(2)] = kind
    return out


def json_expr(paths: dict[str, str], group: set, groups: int, seed: int) -> str:
    """A ClickHouse expression that writes one JSON object with these paths, nested (`a.b` is {"a": {"b": ..}}): a group
    path has `groups` distinct values, a string 50, a number 0 to 999, a bool true on one row in ten."""
    tree: dict = {}
    for path, kind in sorted(paths.items()):
        node = tree
        parts = path.split(".")
        for p in parts[:-1]:
            nxt = node.get(p)
            if not isinstance(nxt, dict):
                nxt = node[p] = {}
            node = nxt
        if not isinstance(node.get(parts[-1]), dict):
            node[parts[-1]] = (kind, path in group)
    k = [seed]

    def val(kind: str, grouped: bool) -> str:
        k[0] += 1
        h = f"cityHash64(number, {k[0]})"
        if grouped:
            return f"concat('\"', 'g', toString(intDiv(number, {ROWS_PER_GROUP}) % {max(groups, 1)}), '\"')"
        if kind == "number":
            return f"toString({h} % 1000)"
        if kind == "bool":
            return f"if({h} % 10 = 0, 'true', 'false')"
        if kind == "array":
            return f"concat('[\"v', toString({h} % 50), '\"]')"
        return f"concat('\"v', toString({h} % 50), '\"')"

    def obj(node: dict) -> list[str]:
        parts: list[str] = ["'{'"]
        for i, (key, v) in enumerate(node.items()):
            parts.append(("'," if i else "'") + json.dumps(key) + ":'")
            parts.extend(obj(v) if isinstance(v, dict) else [val(*v)])
        parts.append("'}'")
        return parts
    return "concat(" + ", ".join(obj(tree)) + ")"


def _profile_for(prof: dict, table: str, rows: int, eq: dict, group_text: list[str], sql: str, types: dict, engine: str) -> dict:
    """The profile with `table` at `rows` rows: one value on every column the statement compares with one value, a
    grouped column at one value per ROWS_PER_GROUP rows, a JSON column with the paths the statement reads."""
    out = copy.deepcopy(prof)
    groups = max(1, rows // ROWS_PER_GROUP)
    grouped_cols = {m.lower() for g in group_text for m in re.findall(r"[A-Za-z_]\w*", g)}
    jp = json_paths(sql, list(types)) if engine == "clickhouse" else {}
    group_paths = {p for g in group_text for c, ps in json_paths(g, list(types)).items() for p in ps}
    for t in out.get("tables") or []:
        if t["name"].split(".")[-1].lower() != table:
            continue
        t["rows"] = rows
        t["fixtures"] = []
        cols = []
        named = {c["name"].lower() for c in t.get("columns") or []}
        for c in t.get("columns") or []:
            n = c["name"].lower()
            if n in eq:
                cols.append({"name": c["name"], "kind": "constant", "value": eq[n]})
            elif n in jp and re.match(r"(?i)^json\b", types.get(c["name"], types.get(n, ""))):
                cols.append({"name": c["name"], "kind": "expr", "sql": json_expr(jp[n], group_paths, groups, 7000 + len(cols))})
            elif n in grouped_cols:
                cols.append({**c, "kind": "key", "distinct": groups})
            else:
                cols.append(c)
        for n, v in eq.items():     # a compared column the profile did not describe
            if n not in named and any(k.lower() == n for k in types):
                cols.append({"name": next(k for k in types if k.lower() == n), "kind": "constant", "value": v})
        t["columns"] = cols
    return out


def _main_step(m, engine: str) -> str:
    """The plan's main step in a few words, for the plan shape compared between sizes."""
    if engine == "clickhouse":
        if m.total_marks and m.selected_marks < m.total_marks:
            return f"index: reads {m.selected_marks:,} of {m.total_marks:,} granules"
        return f"full scan of {m.total_marks:,} granules" if m.total_marks else "full scan"
    text = (m.explain or "").lower()
    for word in ("index only scan", "index scan", "bitmap", "seq scan"):
        if word in text:
            return word
    return "not obtained: no plan line"


def _inline_params(sql: str, params: dict) -> str:
    from ..engines.clickhouse import inline_aggregate_params
    return inline_aggregate_params(sql, params)


def run(root: Path, it: dict, found: dict, st: dict, config: dict, log=lambda s: None) -> dict:
    """CodeCop's own three sizes of one new read: {figures, limit, run} (Shown), or raises Cannot with the reason.
    The three steps in this process: prepare (the repository), measure (the sandbox), finish (the limit)."""
    req = prepare(root, it, found, st, config)
    return finish(it, req, measure(req, log))


# ---- prepare: everything that needs the repository, as one self-contained request (schemas/sizes.schema.json) ----------

def prepare(root: Path, it: dict, found: dict, st: dict, config: dict) -> dict:
    """The sizes request of one new read: the statement as sent, the engine and version, the tables' definitions and
    profile, the table that grows and its sizes, the run's bounds and the row's limit spec. Data only: no repository code
    or file goes in it, so it can be measured on CodeCop's runner (measure) as well as here. Raises Cannot."""
    from . import sandbox as SB
    spec = (it.get("detail") or {}).get("limit") or {}
    if spec.get("gap"):
        raise Cannot(WHY["gap"])
    if spec.get("nothing"):
        raise Cannot(WHY["nothing"])
    ref = found["ctx"]["sites"].get(it["id"]) or {}
    site = ref.get("site") or {}
    engine = site.get("engine") or (it.get("detail") or {}).get("engine") or ""
    switched = ""
    if engine == "sqlite" and postgres_too(root):
        # SQLite for a local install, PostgreSQL in production (its driver is a dependency): sizes on what production runs
        engine, switched = "postgres", "run on PostgreSQL: the repository's dependencies name a PostgreSQL driver beside SQLite"
    if engine not in ENGINES:
        raise Cannot(WHY["engine"].format(engine=engine or "not known"))
    if spec.get("kind") == "list" or (not spec.get("table") and str(spec.get("grows") or "").startswith("values in the list")):
        raise Cannot(WHY["kind"].format(grows=spec.get("grows") or "a list"))
    inv = found["ctx"].get("inventory")
    if inv is None:
        raise Cannot("the statement was not read (discovery stopped)")
    rank, prof, cand, why = SB._candidate(inv, {**site, "engine": engine}, engine, config)
    if cand is None:
        raise Cannot(f"CodeCop cannot build its tables here: {why}")
    table = str(spec.get("table") or "").lower() or (str((cand.get("tables") or [""])[0]).split(".")[-1].lower())
    if not table or not any(d["name"].split(".")[-1].lower() == table for d in rank.get("table_definitions") or []):
        raise Cannot(f"no definition of {table or 'the table that grows'} in the repository's schema files")
    s = settings(st)
    sizes, note = plan_sizes(spec, int(s["sizes_max_rows"]))
    params = cand.get("params") or {}
    from .. import engines
    eng = engines.get(engine)
    try:
        version = eng.resolve_version(None).get("version") or eng.default_version
    except Exception:       # noqa: BLE001
        version = getattr(eng, "default_version", "")
    coded = RV.code_list_len(root, it.get("where") or "")     # a list the code writes out (`[session_id]`): its length
    req = {"schema_version": REQUEST_VERSION, "engine": engine, "version": str(version or ""),
           "statement": {"sql": _inline_params(cand["baseline_sql"], params), "baseline_sql": cand["baseline_sql"], "params": params},
           "table": table, "sizes": sizes, "definitions": rank["table_definitions"], "profile": prof,
           # what sizes the load (bench.copies_of): the tables each candidate reads and the kinds of its variants
           "candidates": [{"tables": [str(t) for t in c.get("tables") or []], "variants": [{"kind": str(v.get("kind") or "")}
                                                                                          for v in c.get("variants") or []]}
                          for c in rank.get("candidates") or []],
           "list_len": int(coded[0]) if coded else int(s["sizes_list_len"]), "list_len_from_code": coded[1] if coded else "",
           "settings": {k: s[k] for k in BOUNDS}, "limit": spec, "notes": {"switched": switched, "scaled": note}}
    # as it would travel: what runs here is exactly what CodeCop's runner would run
    return json.loads(json.dumps(req, default=str))


# ---- the request read as untrusted data (CodeCop's runner measures what a signed-in developer sent) ---------------------

REQUEST_VERSION = 1
BOUNDS = ("sizes_max_rows", "sizes_max_gb", "sizes_max_s", "sizes_timeout_s", "sizes_threads")
MAX_REQUEST_BYTES = 2 * 1024 * 1024
NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]{0,126}(\.[A-Za-z_][A-Za-z0-9_$]{0,126}){0,2}$")
VERSION = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,39}$|^$")
PARAM = re.compile(r"^[A-Za-z0-9_]{1,64}$")


def _bad(why: str) -> Cannot:
    return Cannot(f"the sizes request is not valid: {why}")


def _scalar(v) -> bool:
    return v is None or isinstance(v, (str, int, float, bool)) and not (isinstance(v, str) and len(v) > 4000)


def clean_request(req, caps: dict | None = None) -> dict:
    """The request checked field by field (schemas/sizes.schema.json) and its bounds capped: by `caps` (the server's
    settings on CodeCop's runner), never above DEFAULTS' kind of numbers. Unknown keys are dropped. Raises Cannot."""
    if not isinstance(req, dict):
        raise _bad("not an object")
    if len(json.dumps(req, default=str)) > MAX_REQUEST_BYTES:
        raise _bad(f"over {MAX_REQUEST_BYTES // 1024 // 1024} MB")
    if req.get("schema_version") != REQUEST_VERSION:
        raise _bad(f"schema_version must be {REQUEST_VERSION}")
    engine = req.get("engine")
    if engine not in ENGINES:
        raise _bad(f"engine must be one of {', '.join(ENGINES)}")
    version = str(req.get("version") or "")
    if not VERSION.match(version):
        raise _bad("version has unexpected characters")
    st = req.get("statement")
    if not isinstance(st, dict) or not isinstance(st.get("sql"), str) or not st["sql"].strip() or len(st["sql"]) > 200_000:
        raise _bad("statement.sql must be the statement's text (at most 200,000 characters)")
    base = st.get("baseline_sql") if isinstance(st.get("baseline_sql"), str) else st["sql"]
    params = st.get("params") or {}
    if not isinstance(params, dict) or len(params) > 200 or not all(
            PARAM.match(str(k)) and (_scalar(v) or isinstance(v, list) and len(v) <= 10_000 and all(_scalar(x) for x in v))
            for k, v in params.items()):
        raise _bad("statement.params must map short names to values or lists of values")
    defs = req.get("definitions")
    if not isinstance(defs, list) or not 1 <= len(defs) <= 200 or not all(
            isinstance(d, dict) and isinstance(d.get("name"), str) and NAME.match(d["name"]) and isinstance(d.get("create_sql"), str)
            and len(d["create_sql"]) <= 200_000 for d in defs):
        raise _bad("definitions must be 1 to 200 tables, each {name, create_sql}")
    table = str(req.get("table") or "").lower()
    if not NAME.match(table) or not any(d["name"].split(".")[-1].lower() == table for d in defs):
        raise _bad("table must name one of the definitions")
    prof = req.get("profile")
    if not isinstance(prof, dict) or not isinstance(prof.get("tables"), list) or len(prof["tables"]) > 200 or not all(
            isinstance(t, dict) and isinstance(t.get("name"), str) and NAME.match(t["name"]) and isinstance(t.get("columns") or [], list)
            and len(t.get("columns") or []) <= 2000 and all(isinstance(c, dict) and isinstance(c.get("name"), str) for c in t.get("columns") or [])
            and isinstance(t.get("rows") or 0, (int, float)) and not isinstance(t.get("rows"), bool) for t in prof["tables"]):
        raise _bad("profile.tables must be at most 200 tables, each {name, rows, columns: [{name, ...}]}")
    sizes = req.get("sizes")
    if not isinstance(sizes, list) or not 1 <= len(sizes) <= 5 or not all(
            isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= 10 ** 10 for n in sizes):
        raise _bad("sizes must be 1 to 5 row counts")
    cands = req.get("candidates") or []
    if not isinstance(cands, list) or len(cands) > 50 or not all(
            isinstance(c, dict) and isinstance(c.get("tables") or [], list) and all(isinstance(t, str) for t in c.get("tables") or [])
            and isinstance(c.get("variants") or [], list) and all(isinstance(v, dict) and isinstance(v.get("kind") or "", str)
                                                                  for v in c.get("variants") or []) for c in cands):
        raise _bad("candidates must be at most 50 {tables, variants: [{kind}]}")
    cands = [{"tables": list(c.get("tables") or []), "variants": [{"kind": v.get("kind") or ""} for v in c.get("variants") or []]}
             for c in cands]
    list_len = req.get("list_len")
    if not isinstance(list_len, int) or isinstance(list_len, bool) or not 1 <= list_len <= 10_000:
        raise _bad("list_len must be 1 to 10,000")
    given = req.get("settings") if isinstance(req.get("settings"), dict) else {}
    bounds = {}
    for k in BOUNDS:
        v = given.get(k)
        v = DEFAULTS[k] if not isinstance(v, (int, float)) or isinstance(v, bool) or v <= 0 else v
        cap = (caps or {}).get(k)
        if isinstance(cap, (int, float)) and not isinstance(cap, bool) and cap > 0:
            v = min(v, cap)
        bounds[k] = type(DEFAULTS[k])(v)
    notes = req.get("notes") if isinstance(req.get("notes"), dict) else {}
    return {"schema_version": REQUEST_VERSION, "engine": engine, "version": version,
            "statement": {"sql": st["sql"], "baseline_sql": base, "params": params}, "table": table, "sizes": sorted(set(sizes)),
            "definitions": defs, "profile": prof, "candidates": cands, "list_len": list_len,
            "list_len_from_code": str(req.get("list_len_from_code") or "")[:200], "settings": bounds,
            "limit": req.get("limit") if isinstance(req.get("limit"), dict) else {},
            "notes": {k: str(notes.get(k) or "")[:400] for k in ("switched", "scaled")}}


# ---- measure: the sandbox only (here, or on CodeCop's runner) -----------------------------------------------------------

def measure(req: dict, log=lambda s: None, caps: dict | None = None) -> dict:
    """Run a sizes request in a fresh sandbox: each size loaded, the values bound from its rows, the statement measured.
    {points: [per size], info: {...}, stopped, scaled}; raises Cannot with the reason. Nothing of a repository is read."""
    req = clean_request(req, caps)
    engine, table, s = req["engine"], req["table"], req["settings"]
    sizes, scaled = plan_sizes({"sizes": req["sizes"]}, int(s["sizes_max_rows"]))
    sql, params = req["statement"]["sql"], req["statement"]["params"]
    base_sql = req["statement"]["baseline_sql"]
    prof = req["profile"]
    defs = req["definitions"]
    eq = _eq_columns(sql, engine, params)
    group_text = _group_paths(sql, engine)
    from .. import bench, engines
    from ..engines.base import SandboxError
    eng = engines.get(engine)
    try:
        version = eng.resolve_version(req["version"] or None).get("version") or eng.default_version
    except Exception:       # noqa: BLE001
        version = getattr(eng, "default_version", "")
    t0 = time.monotonic()
    pts: list[dict] = []
    stopped = ""
    info: dict = {"engine": engine, "version": version, "table": table, "sizes_planned": sizes,
                  "pinned": sorted(eq)[:8], "rows_per_group": ROWS_PER_GROUP if group_text else None}
    coded = (req["list_len"], req["list_len_from_code"]) if req["list_len_from_code"] else None
    try:
        sb = eng.sandbox(version)
    except SandboxError as e:
        raise Cannot(_plain(str(e))) from e
    try:
        try:
            sb.__enter__()
        except SandboxError as e:
            raise Cannot(_plain(str(e))) from e
        info["server"] = sb.server_version()
        if hasattr(sb, "set_statement_timeout"):
            sb.set_statement_timeout(float(s["sizes_timeout_s"]))
        if hasattr(sb, "thread_override") and int(s["sizes_threads"]) > 0:
            # the same threads on every machine and every run: ClickHouse's memory and CPU follow its thread count
            sb.thread_override = int(s["sizes_threads"])
        for d in defs:
            sb.create_table(d)
        types = {}
        try:
            types = sb.column_types(next(d["name"] for d in defs if d["name"].split(".")[-1].lower() == table))
        except Exception:       # noqa: BLE001 -- no types: JSON columns keep their profile
            types = {}
        for size in sizes:
            if time.monotonic() - t0 > float(s["sizes_max_s"]):
                stopped = f"the run passed its {int(s['sizes_max_s'])} s cap before {rules.num_words(size)}"
                break
            p = _profile_for(prof, table, size, eq, group_text, base_sql, types, engine)
            log(f"sizes: loading {size:,} rows into {table}")
            loaded = bench.load_tables(sb, {"table_definitions": defs, "candidates": req["candidates"], "engine": engine}, p, size, 1.0,
                                       log, min_table_rows=1)
            bad = [e for e in loaded if not e.get("ok")]
            if bad:
                raise Cannot(f"the generated rows did not load into {bad[0]['name']}: {_plain(str(bad[0].get('error') or ''))}")
            disk = sum(int(e.get("bytes_on_disk") or 0) for e in loaded)
            if disk > float(s["sizes_max_gb"]) * 1e9:
                stopped = f"the tables passed {s['sizes_max_gb']:g} GB on disk at {rules.num_words(size)}"
                break
            counted = _count(sb, table)
            bound, drawn = RV.bind(sb, sql, params, table, engine, int(req["list_len"]))
            info["values"] = _values_note(drawn, coded)
            m = sb.measure(sql, bound, runs=RUNS)
            if not m.ok:
                err = m.error or "the server did not run it"
                if pts and re.search(r"(?i)timeout|TIMEOUT_EXCEEDED|time limit|memory limit", err):
                    stopped = f"at {rules.num_words(size)} the statement passed the sandbox's {int(s['sizes_timeout_s'])} s limit"
                    pts.append(_point(size, counted, table, [float(s["sizes_timeout_s"]) * 1000] * 3, m, engine))
                    break
                raise Cannot(f"the sandbox's server refused the statement: {_plain(err)}")
            runs = sorted(m.runs or [m.duration_ms])
            if counted and (int(m.result_rows or 0) == 0 or int(m.read_rows or 0) == 0):
                # nothing came back (or nothing was read) even with values from the rows made for it: the times say nothing
                raise Cannot(no_rows_words(size, counted, table, drawn))
            pts.append({**_point(size, counted, table, runs, m, engine), **measures_of(m, engine)})
            pts[-1]["_read"] = int(m.read_rows or 0)
            log(f"sizes: {size:,} rows: p50 {pts[-1]['p50_ms']:.1f} ms")
    finally:
        try:
            sb.__exit__(None, None, None)
        except Exception:       # noqa: BLE001
            pass
    if len(pts) < 2:
        raise Cannot(stopped or "fewer than two sizes ran")
    info["read_rows"] = [p.pop("_read", 0) for p in pts]
    info.update(seconds=round(time.monotonic() - t0, 1), ran=[p["size"] for p in pts])
    return {"points": pts, "info": info, "stopped": stopped, "scaled": scaled}


# ---- finish: the limit, by the same rules wherever the sizes ran --------------------------------------------------------

def finish(it: dict, req: dict, got: dict) -> dict:
    """{figures, limit, run} from a request and what measure returned: the row's own limit spec (expected value, budgets)
    and rules.limit_of, so a run on CodeCop's runner reads in the same words as one here."""
    spec = (it.get("detail") or {}).get("limit") or {}
    pts = [dict(p) for p in got.get("points") or []]
    info = dict(got.get("info") or {})
    if len(pts) < 2:
        raise Cannot(str(got.get("stopped") or "fewer than two sizes ran"))
    engine, version = req["engine"], info.get("version") or req.get("version") or ""
    fig = rules.figures_of({"grows": "as named", "statement": "prepared",
                            "command": f"CodeCop's sandbox: {engine} {info.get('server') or version}, generated rows",
                            "sizes": pts}, spec, strict=False)
    lim = rules.limit_of(fig, spec)
    notes_in = req.get("notes") or {}
    note = notes_in.get("scaled") or got.get("scaled") or ""
    stopped = got.get("stopped") or ""
    exp_n = float((spec.get("expected") or {}).get("n") or 0)
    beyond = bool(exp_n and exp_n > pts[-1]["size"] and lim.get("limit") and lim["limit"] > pts[-1]["size"])
    notes = [x for x in (notes_in.get("switched") or "", note, stopped) if x]
    if beyond and not note:
        notes.append(f"CodeCop ran up to {rules.num_words(pts[-1]['size'])}; the limit above that is estimated beyond what was run")
    if info.get("rows_per_group"):
        notes.append(f"about {ROWS_PER_GROUP} rows per value of what it groups by")
    if info.get("values"):
        notes.append(info["values"])
    info["notes"] = notes
    if beyond or note:
        lim["beyond"] = True
        if not rules.measured(pts) and pts[-1]["p50_ms"] < 50 and lim.get("verdict") in ("holds", "open") and lim.get("how") in ("flat", "extrapolated"):
            # a few milliseconds at every size the sandbox held: fixed costs, not the curve; no limit is read past them
            lim.update(verdict="unsure", unsure=f"at most {rules.ms_words(pts[-1]['p50_ms'])} at the sizes run, too little to tell how it "
                                                f"grows past {rules.num_words(pts[-1]['size'])}")
    return {"figures": fig, "limit": lim, "run": info}


def _values_note(drawn: list[dict], coded: tuple[int, str] | None = None) -> str:
    """What the run's lists were given, in a few words ('' when the statement takes no list)."""
    lens = sorted({len(d["values"]) for d in drawn if d.get("list") and len(d["params"]) == 1 and d.get("values")})
    if not lens:
        return ""
    n = str(lens[0]) if len(lens) == 1 else f"{lens[0]} to {lens[-1]}"
    words = f"each list it takes held {n} {'value' if n == '1' else 'values'} found in the rows made"
    return words + (f", as many as the code passes ({coded[1]})" if coded and lens == [coded[0]] else "")


def no_rows_words(size: int, counted: int, table: str, drawn: list[dict]) -> str:
    """Why a run said nothing, in plain words: the statement returned (or read) no rows of those made for it."""
    miss = RV.missing_words(drawn)
    head = f"at {rules.num_words(size)} rows the statement found none of the {counted:,} {table} rows made for it"
    if miss:
        return f"{head}: {miss}, so its times would say nothing"
    if drawn:
        return (f"{head}, even with the values it is given taken from those rows: another of its filters matches none of them "
                "(a time window, a join or a condition CodeCop could not read), so its times would say nothing")
    return f"{head}: CodeCop found no value it compares that it could take from the rows, so its times would say nothing"


def _count(sb, table: str) -> int:
    try:
        got = sb.rows(f"SELECT count() AS n FROM {table}" if sb.engine == "clickhouse" else f"SELECT count(*) AS n FROM {table}")
        return int((got or [{}])[0].get("n") or 0)
    except Exception:       # noqa: BLE001
        return 0


def measures_of(m, engine: str) -> dict:
    """What one size read and used, as the engine counts it, for the limit (rules.SIZE_MEASURES, SIZE_TIMES):
    ClickHouse (system.query_log of the fastest run): rows and uncompressed bytes read, the least peak memory of the runs, whether
    a sort or aggregation went to disk, CPU time (user + system) of the fastest run. PostgreSQL (EXPLAIN ANALYZE, BUFFERS):
    rows the scans fetched, shared, local and temp pages hit or read times the block size, the sort and hash memory of
    the plan's nodes and whether one spilled; no CPU time. Every engine: the fastest run's wall time. Another engine: {}
    (its limit rests on time, as before)."""
    runs = [float(x) for x in (getattr(m, "runs", None) or []) if x is not None]
    if engine == "clickhouse":
        detail = getattr(m, "runs_detail", None) or {}
        cpu = [float(x) for x in detail.get("cpu_ms") or [] if x is not None]
        mem = [int(x) for x in detail.get("memory_bytes") or [] if x]
        # the least memory a run needed: what the query itself holds; the most of several runs adds the server's noise
        out = {"read_rows": int(m.read_rows or 0), "read_bytes": int(m.read_bytes or 0), "memory_bytes": min(mem) if mem else int(m.memory_bytes or 0),
               "spilled": 1 if int(getattr(m, "spill_bytes", 0) or 0) > 0 else 0}
        if cpu:
            out["cpu_ms"] = round(min(cpu), 3)
    elif engine == "postgres":
        block = int(getattr(m, "block_size", 8192) or 8192)
        pages = int(getattr(m, "shared_hit_blocks", 0) or 0) + int(getattr(m, "shared_read_blocks", 0) or 0) + \
            int(getattr(m, "local_blocks", 0) or 0) + int(getattr(m, "temp_blocks", 0) or 0)
        out = {"read_rows": int(m.read_rows or 0), "read_bytes": pages * block, "memory_bytes": int(m.memory_bytes or 0),
               "spilled": 1 if int(getattr(m, "spill_bytes", 0) or 0) > 0 or int(getattr(m, "temp_blocks", 0) or 0) > 0 else 0}
    else:
        return {}
    if runs:
        out["best_ms"] = round(min(runs), 3)
    return out


def _point(size: int, counted: int, table: str, runs: list[float], m, engine: str) -> dict:
    runs = sorted(runs) or [0.0]
    p50 = runs[len(runs) // 2]
    p95 = runs[min(len(runs) - 1, math.ceil(0.95 * len(runs)) - 1)]
    out = {"size": size, "rows": {table: counted or size}, "data": "generated", "runs": len(runs), "p50_ms": round(p50, 2),
           "p95_ms": round(max(p95, p50), 2), "rows_returned": int(m.result_rows or 0), "plan": _main_step(m, engine)}
    if getattr(m, "result_bytes", None) is not None:
        out["result_bytes"] = int(m.result_bytes)
    return out


def _plain(text: str) -> str:
    """A server's or runtime's message cut to its first line, without the parser's token dumps."""
    line = " ".join(str(text or "").split())
    line = re.sub(r"<Token[^>]*>", "", line)
    line = re.sub(r"\(version [\d.]+[^)]*\)", "", line)
    return line[:240] or "no reason given"


def words(it: dict, got: dict) -> str:
    """The row's result line: CodeCop's limit words, with how it ran."""
    spec = (it.get("detail") or {}).get("limit") or {}
    line = rules.limit_words(got["figures"], got["limit"], spec).replace("`.", "`")
    notes = (got.get("run") or {}).get("notes") or []
    return ("CodeCop ran 3 sizes in its sandbox: " if len(got["figures"]["sizes"]) >= 3 else
            f"CodeCop ran {len(got['figures']['sizes'])} sizes in its sandbox: ") + line + (" (" + "; ".join(notes) + ")" if notes else "")
