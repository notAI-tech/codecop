"""A new query's limit ("Holds up to"): what grows, read from the statement and the indexes the repository declares, and
the row's limit detail (`detail.limit`) the answer is checked against. The arithmetic (the fit, the budgets, the words) is
rules.py's, shared with the server; this module only reads.

What grows, by reading (each table of FROM and JOIN):
  - equality on every column of a primary key or a unique index: at most one row, nothing grows;
  - equality on the leading column of an index: rows per that value grow ("asset rows per albumId");
  - a filter or a join with no usable index: rows in the table grow;
  - an IN list, `= ANY($n)` or `unnest($n)`: the list's length multiplies;
  - GROUP BY, DISTINCT or a window's PARTITION BY: unique values of those columns;
  - ORDER BY with LIMIT on an index that serves the order: bounded;
  - json_agg / array_agg / string_agg over grown rows: the result's bytes grow too.
"Nothing grows" when every table is reached by a unique key or an index-ordered LIMIT and no list is open. Read only:
nothing here runs a statement.
"""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path

from . import rules

CREATE_TABLE = re.compile(r"(?is)\bcreate\s+(?:unlogged\s+|temp(?:orary)?\s+)?table\s+(?:if\s+not\s+exists\s+)?([\w.\"`\[\]]+)\s*\((.*?)\)\s*(?:;|with\b|partition\b|inherits\b|tablespace\b|$)")
CREATE_INDEX = re.compile(r"(?is)\bcreate\s+(unique\s+)?index\s+(?:concurrently\s+)?(?:if\s+not\s+exists\s+)?(?:[\w\"`]+\s+)?on\s+(?:only\s+)?"
                          r"([\w.\"`]+)\s*(?:using\s+\w+\s*)?\(([^;]*?)\)\s*(?:where\b[^;]*)?(?:;|$)")
ALTER_PK = re.compile(r"(?is)\balter\s+table\s+(?:only\s+)?(?:if\s+exists\s+)?([\w.\"`]+)\s+add\s+(?:constraint\s+[\w\"`]+\s+)?(primary\s+key|unique)\s*\(([^)]*)\)")
PRISMA_MODEL = re.compile(r"(?s)\bmodel\s+(\w+)\s*\{(.*?)\n\}")
ENTITY = re.compile(r"""@Entity\(\s*(?:['"](\w+)['"]|\{[^}]*name:\s*['"](\w+)['"][^}]*\})?\s*\)\s*(?:export\s+)?class\s+(\w+)""")
SQLA_TABLE = re.compile(r"""__tablename__\s*=\s*['"](\w+)['"]""")
MAX_SCHEMA_FILES = 600
MAX_SCHEMA_BYTES = 1_500_000
AGG_BYTES = re.compile(r"(?i)\b(json_agg|jsonb_agg|array_agg|string_agg|json_object_agg|group_concat|groupArray)\s*\(")


CH_ORDER = re.compile(r"(?is)\bcreate\s+table\s+(?:if\s+not\s+exists\s+)?([\w.\"`]+)[^;]*?\bengine\s*=\s*\w*MergeTree\b[^;]*?\b(?:primary\s+key|order\s+by)\s*(?:\(((?:[^()]|\([^()]*\))*)\)|([\w`\"]+))")


def _key_cols(text: str) -> list[str]:
    """A sorting key's columns: `tenant_id, toStartOfHour(timestamp), id` -> [tenant_id, timestamp, id] (a function of one
    column counts as that column: it keeps the order the column has)."""
    out = []
    for part in re.split(r",(?![^()]*\))", text):
        names = re.findall(r"[A-Za-z_]\w*", part.replace("`", "").replace('"', ""))
        cols = [n for n in names if not re.match(r"(?i)^(to\w+|intDiv|cityHash64|sipHash64|xxHash64|murmurHash\w*|tuple|lower|upper|date|toDate)$", n)]
        if cols:
            out.append(cols[-1].lower())
    return out


def _clean(name: str) -> str:
    return re.sub(r"[\"`\[\]]", "", str(name or "")).split(".")[-1].strip().lower()


def _cols(text: str) -> list[str]:
    out = []
    for part in re.split(r",(?![^()]*\))", text):
        p = part.strip()
        m = re.match(r"[\"`]?(\w+)[\"`]?", p)
        if not m:
            continue
        if "(" in p.split(" ")[0]:       # an expression index: (lower(name)); kept as the expression's text
            out.append(" ".join(p.lower().split()))
        else:
            out.append(m.group(1).lower())
    return out


def schema_indexes(root: Path, globs: list[str], max_files: int = MAX_SCHEMA_FILES, extra: list[str] | None = None) -> dict:
    """{table: [{"cols": [..], "unique": bool}]} from the repository's SQL, Prisma, TypeORM and SQLAlchemy definitions (read
    as text; a later definition adds to an earlier one). `extra`: the change's own files (a new migration is not tracked yet)."""
    from ..discover import list_files
    try:
        files = list_files(Path(root))
    except Exception:       # noqa: BLE001 -- no listing: nothing declared
        files = []
    files = list(dict.fromkeys(list(files) + [f for f in extra or [] if (Path(root) / f).is_file()]))
    keep = [f for f in files if (f.endswith((".sql", ".prisma")) or any(fnmatch.fnmatch(f.lower(), g) for g in globs)
                                 or re.search(r"(?i)(^|/)(models?|schemas?|entities|tables?)(/|\.py$)", f))
            and not re.search(r"(^|/)(node_modules|vendor|dist|build|\.git)/", f)]
    if len(keep) > max_files:       # the files that define a table the changed code names first (items._schema_rank)
        from .items import _schema_rank, _src_words
        words = _src_words(Path(root), [f for f in extra or [] if not f.endswith(".sql")])
        keep = sorted(keep, key=lambda f: _schema_rank(Path(root), f, words))
    keep = keep[:max_files]
    out: dict[str, list] = {}

    def add(t, cols, unique):
        t = _clean(t)
        if t and cols and {"cols": cols, "unique": unique} not in out.setdefault(t, []):
            out[t].append({"cols": cols, "unique": unique})

    for rel in keep:
        try:
            p = Path(root) / rel
            if p.stat().st_size > MAX_SCHEMA_BYTES:
                continue
            text = p.read_text(errors="replace")
        except OSError:
            continue
        low = text.lower()
        if "create table" in low or "create index" in low or "create unique" in low:
            for m in CH_ORDER.finditer(text):       # a ClickHouse MergeTree's sorting key is its index (a prefix of it serves a filter)
                cols = _key_cols(m.group(2) or m.group(3) or "")
                if cols:
                    add(m.group(1), cols, False)
            for m in CREATE_TABLE.finditer(text):
                t, body = m.group(1), m.group(2)
                for line in re.split(r",(?![^()]*\))", body):
                    ln = " ".join(line.split())
                    pk = re.match(r"(?i)(?:constraint\s+\S+\s+)?(primary\s+key|unique)\s*\(([^)]*)\)", ln)
                    if pk:
                        add(t, _cols(pk.group(2)), True)
                        continue
                    col = re.match(r"[\"`]?(\w+)[\"`]?\s+\w", ln)
                    if col and re.search(r"(?i)\bprimary\s+key\b|\bunique\b", ln):
                        add(t, [col.group(1).lower()], True)
            for m in CREATE_INDEX.finditer(text):
                add(m.group(2), _cols(m.group(3)), bool(m.group(1)))
            for m in ALTER_PK.finditer(text):
                add(m.group(1), _cols(m.group(3)), True)
        if rel.endswith(".prisma"):
            for m in PRISMA_MODEL.finditer(text):
                t = m.group(1)
                mapped = re.search(r'@@map\("(\w+)"\)', m.group(2))
                t = mapped.group(1) if mapped else t
                for ln in m.group(2).splitlines():
                    f = re.match(r"\s*(\w+)\s+\w+", ln)
                    if f and re.search(r"@id\b|@unique\b", ln):
                        add(t, [f.group(1).lower()], True)
                for x in re.finditer(r"@@(id|unique|index)\(\[([^\]]*)\]", m.group(2)):
                    add(t, _cols(x.group(2)), x.group(1) != "index")
        if "@Entity" in text:
            for m in ENTITY.finditer(text):
                t = m.group(1) or m.group(2) or re.sub(r"(?<!^)(?=[A-Z])", "_", m.group(3)).lower()
                body = text[m.end():m.end() + 20000]
                for x in re.finditer(r"@Primary(?:Generated)?Column\([^)]*\)\s*(?:\w+\s+)*(\w+)\s*[:!?]", body):
                    add(t, [x.group(1).lower()], True)
                for x in re.finditer(r"@(Index|Unique)\(\s*(?:['\"]\w+['\"]\s*,\s*)?\[([^\]]*)\]([^)]*)\)", body):
                    add(t, [c.strip(" '\"").lower() for c in x.group(2).split(",") if c.strip(" '\"")],
                        x.group(1) == "Unique" or "unique: true" in x.group(3))
                for x in re.finditer(r"@Column\(\{[^}]*unique:\s*true[^}]*\}\)\s*(?:\w+\s+)*(\w+)\s*[:!?]", body):
                    add(t, [x.group(1).lower()], True)
        if "table=True" in text:        # SQLModel: the table is the class name in lower case unless __tablename__ says
            for m in re.finditer(r"class\s+(\w+)\s*\([^)]*\btable\s*=\s*True[^)]*\)\s*:", text):
                body = text[m.end():m.end() + 8000]
                nxt = re.search(r"\n(?:class|def)\s", body)
                body = body[:nxt.start()] if nxt else body
                named = SQLA_TABLE.search(body)
                t = named.group(1) if named else m.group(1).lower()
                for x in re.finditer(r"(\w+)\s*:[^=\n]*=\s*Field\(([^\n]*)", body):
                    if "primary_key=True" in x.group(2) or "unique=True" in x.group(2):
                        add(t, [x.group(1).lower()], True)
                    elif "index=True" in x.group(2) or "foreign_key=" in x.group(2) and "index=True" in x.group(2):
                        add(t, [x.group(1).lower()], False)
        if "__tablename__" in text:
            for m in SQLA_TABLE.finditer(text):
                body = text[m.end():m.end() + 8000]
                nxt = re.search(r"\n(?:class|def)\s", body)
                body = body[:nxt.start()] if nxt else body
                for x in re.finditer(r"(\w+)\s*(?::[^=\n]*)?=\s*(?:mapped_column|Column)\(([^\n]*)", body):
                    if "primary_key=True" in x.group(2) or "unique=True" in x.group(2):
                        add(m.group(1), [x.group(1).lower()], True)
                    elif "index=True" in x.group(2):
                        add(m.group(1), [x.group(1).lower()], False)
    return out


# ---- what grows ----------------------------------------------------------------------------------------------------------

def _col_name(c) -> str:
    return str(getattr(c, "name", "") or "").lower()


def _is_param(node) -> bool:
    from sqlglot import exp
    return isinstance(node, (exp.Placeholder, exp.Parameter, exp.Literal, exp.Null, exp.Boolean)) or \
        (isinstance(node, exp.Cast) and _is_param(node.this)) or (isinstance(node, exp.Anonymous) and str(node.this).lower() == "uuid")


def driver_of(sql: str, indexes: dict | None = None, engine: str = "postgres") -> dict:
    """What grows in one statement: {nothing: bool, grows: words, unit: what a size counts, kind: rows|per|list|unique,
    table: the table a size is counted in, counts: rows|"" (whether a size is a row count of `table`), why: one line,
    bytes: True when json/array aggregation makes the result grow too}; {"unread": why} when it cannot be read."""
    from ..assist import _parse
    from sqlglot import exp
    indexes = indexes or {}
    if not str(sql or "").strip():
        return {"unread": "CodeCop could not read the statement: give it as the app sends it"}
    tree, why = _parse(sql, engine or "postgres")
    if tree is None and engine == "clickhouse":     # a Python driver's markers (`%(shop)s`, `%s`) are bound values too
        tree, why = _parse(re.sub(r"%\(\w+\)s|%s", "?", sql), engine)
    if tree is None and "`" in sql:         # an ORM that quotes names MySQL's way for every engine
        tree, why = _parse(sql.replace("`", '"'), engine or "postgres")
    if tree is None:
        return {"unread": "CodeCop could not read the statement as SQL: give it as the app sends it"}
    inst: dict[str, str] = {}       # each table instance (its alias, or its name) -> the table
    for t in tree.find_all(exp.Table):
        name = _clean(t.name)
        if name:
            inst.setdefault((t.alias_or_name or name).lower(), name)
    ctes = {_clean(c.alias) for c in tree.find_all(exp.CTE)}
    inst = {a: t for a, t in inst.items() if t not in ctes}
    tables = list(inst)
    if not tables:
        return {"nothing": True, "grows": "", "why": "it reads no table"}

    def owner(col) -> str:
        q = str(col.table or "").lower()
        if q and q in inst:
            return q
        if not q and len(tables) == 1:
            return tables[0]
        cn = _col_name(col)
        hits = [a for a in tables if any(cn in ix["cols"] for ix in indexes.get(inst[a], []))]
        return hits[0] if len(hits) == 1 else (q or "")

    eq: dict[str, set] = {t: set() for t in tables}          # columns compared with a value
    joins: list[tuple] = []                                   # (table a, col a, table b, col b)
    lists: list[str] = []
    for node in tree.find_all(exp.EQ):
        l, r = node.left, node.right
        if isinstance(l, exp.Column) and isinstance(r, exp.Column):
            joins.append((owner(l), _col_name(l), owner(r), _col_name(r)))
        elif isinstance(l, exp.Column) and (_is_param(r) or isinstance(r, exp.Any)):
            if isinstance(r, exp.Any):
                lists.append(_col_name(l))
            eq.setdefault(owner(l), set()).add(_col_name(l))
        elif isinstance(r, exp.Any) and l.find(exp.Column) is not None:
            lists.append(f"{l.sql()[:40]}")      # an expression against a list: the list multiplies, no index serves it
        elif isinstance(r, exp.Column) and _is_param(l):
            eq.setdefault(owner(r), set()).add(_col_name(r))
    for node in tree.find_all(exp.In):
        col = node.this
        if isinstance(col, exp.Column):
            vals = node.expressions or []
            # one bound value in IN (...) is an array the driver expands; a written list of values or parameters is fixed
            if node.args.get("unnest") or (len(vals) == 1 and isinstance(vals[0], (exp.Placeholder, exp.Parameter))):
                lists.append(_col_name(col))
            eq.setdefault(owner(col), set()).add(_col_name(col))
    for node in tree.find_all(exp.Unnest):
        params = [x.sql().replace("@", "$") for x in node.find_all(exp.Parameter, exp.Placeholder)]
        lists.append("unnest(" + ", ".join(params[:3]) + ")" if params else "unnest")
    # reach each table: unique (one row), per (rows per a value of an index's leading column), all (every row)
    reach: dict[str, tuple] = {}
    for _ in range(len(tables) + 1):
        for t in tables:
            cols = set(eq.get(t) or ())
            for a, ca, b, cb in joins:
                if a == t and b in reach and b != t:
                    cols.add(ca)
                if b == t and a in reach and a != t:
                    cols.add(cb)
            ixs = indexes.get(inst[t], [])
            if not ixs and "id" in cols:
                ixs = [{"cols": ["id"], "unique": True}]       # no definition read: `id` is the key by every ORM's convention
            if any(ix["unique"] and set(ix["cols"]) <= cols for ix in ixs):
                reach[t] = ("unique", "")
            elif cols:
                lead = next((ix["cols"][0] for ix in ixs if ix["cols"] and ix["cols"][0] in cols), "")
                if lead:
                    reach[t] = ("per", lead)
                elif t not in reach or reach[t][0] == "all":
                    reach[t] = ("all", sorted(cols)[0])
        if all(t in reach for t in tables):
            break
    for t in tables:
        reach.setdefault(t, ("all", ""))
    sel = tree.find(exp.Select)
    limit = tree.args.get("limit") or (sel.args.get("limit") if sel is not None else None)
    order = tree.args.get("order") or (sel.args.get("order") if sel is not None else None)
    group = [g for g in (sel.args.get("group").expressions if sel is not None and sel.args.get("group") else [])]
    distinct = sel is not None and bool(sel.args.get("distinct"))
    windows = list(tree.find_all(exp.Window))
    agg_bytes = bool(AGG_BYTES.search(sql))
    # an index-ordered LIMIT bounds a table reached per value when an index has the value's columns then the order's
    bounded_by_limit = set()
    if limit is not None and order is not None:
        ocols = [_col_name(o.this) for o in order.expressions if isinstance(o.this, exp.Column)]
        for t, (how, lead) in reach.items():
            for ix in indexes.get(inst.get(t, t), []):
                c = ix["cols"]
                fixed = set(eq.get(t) or ())
                i = 0
                while i < len(c) and c[i] in fixed:
                    i += 1
                if ocols and c[i:i + len(ocols)] == ocols:
                    bounded_by_limit.add(t)
    grow = [(inst.get(t, t), how, lead) for t, (how, lead) in reach.items() if how != "unique" and t not in bounded_by_limit]
    grow = list({(t, h): (t, h, ld) for t, h, ld in grow}.values())
    out: dict = {"bytes": agg_bytes}
    if not grow and not lists:
        how = "every table is reached by a unique key" + (" or an index-ordered LIMIT" if bounded_by_limit else "")
        return {"nothing": True, "grows": "", "why": how}
    reasons = []
    pick = None
    for want in ("all", "per"):
        pick = next((g for g in grow if g[1] == want), None)
        if pick:
            break
    pers = [g for g in grow if g[1] == "per"]
    if lists:
        name = lists[0] if lists[0] != "unnest" else "the list"
        out.update(kind="list", grows=f"values in the list ({name})", unit="values in the list", table="", counts="")
        reasons.append(f"an IN list or ANY/unnest on {name}: each value is another lookup")
        if pick:
            reasons.append(f"{pick[0]} is read per value of {pick[2]}" if pick[1] == "per" else
                           f"{pick[0]} has no index for it, so its rows multiply the list (keep them at the expected table size)")
    elif pick and pick[1] == "all":
        t = pick[0]
        out.update(kind="rows", grows=f"rows in {t}", unit=f"rows in {t}", table=t, counts="rows")
        reasons.append(f"{t} is filtered on {pick[2]}, which no index leads" if pick[2] else f"{t} is read with no usable index")
    elif pick and len(pers) > 1:
        # two joins fan out from the same row: their rows multiply (name the product; the agent may say which one it sizes)
        names = [f"{t} rows per {lead}" for t, _h, lead in pers[:2]]
        out.update(kind="per", grows=" × ".join(names), unit=" × ".join(names), table="", counts="")
        reasons.append(f"{pers[0][0]} and {pers[1][0]} are each read per value of one row, so their rows multiply")
    elif pick:
        t, lead = pick[0], pick[2]
        out.update(kind="per", grows=f"{t} rows per {lead}", unit=f"{t} rows per {lead}", table=t, counts="rows")
        reasons.append(f"{t} is reached by its index on {lead}, so it reads every {t} row of one {lead}")
    if (group or distinct or any(w.args.get("partition_by") for w in windows)) and out.get("kind") in ("rows", "per"):
        gcols = [g for g in group if isinstance(g, exp.Column)] or \
            [c for w in windows for c in (w.args.get("partition_by") or []) if isinstance(c, exp.Column)]
        cols = [_col_name(c) for c in gcols if reach.get(owner(c), ("",))[0] != "unique"]
        if cols:
            reasons.append(f"grouped by {', '.join(cols[:3])}: unique values of {', '.join(cols[:3])} grow with it (a sort that may spill)")
    if order is not None and limit is None and out.get("kind") in ("rows", "per"):
        reasons.append("no LIMIT: the rows returned grow too")
    if agg_bytes:
        reasons.append("aggregated into JSON or an array: the result's bytes grow too")
    out["why"] = "; ".join(reasons)[:300]
    out["nothing"] = False
    return out


# ---- the row's limit detail -----------------------------------------------------------------------------------------------

def budget(it: dict, ctx: dict, expected: dict | None, settings: dict) -> tuple[float, str]:
    """(ms, why) a row's time budget: a `must fit in` value recorded for it; 100 ms on a request or a per-item path; 1 s
    otherwise. The two defaults are [prove] query_ms_hot and query_ms (hosted: proof.query_budget_ms)."""
    hot = float(settings.get("query_ms_hot") or rules.LIMIT_DEFAULTS["hot_ms"])
    other = float(settings.get("query_ms") or rules.LIMIT_DEFAULTS["other_ms"])
    if expected and expected.get("fits_in_ms"):
        return float(expected["fits_in_ms"]), "recorded as must fit in"
    if it.get("id") in (ctx.get("in_loop") or set()):
        return hot, "runs per item, in a loop"
    if it.get("file") in (ctx.get("request_files") or set()):
        return hot, "on a request path"
    return other, "not on a request path CodeCop could see"


def read_budget(why: str, settings: dict) -> float:
    """MB a row may read: 100 MB on a request or a per-item path (where its time budget is 100 ms), 1 GB otherwise. The
    two defaults are [prove] query_read_mb_hot and query_read_mb (hosted: proof.query_read_mb_hot / proof.query_read_mb)."""
    hot = why in ("runs per item, in a loop", "on a request path")
    key, default = ("query_read_mb_hot", "hot_read_mb") if hot else ("query_read_mb", "other_read_mb")
    return float(settings.get(key) or rules.LIMIT_DEFAULTS[default])


ROUTE = re.compile(r"""(?x)
    @(?:app|router|api|bp|blueprint)\.(?:get|post|put|patch|delete|route|api_route)\s*\(
  | @(?:Get|Post|Put|Patch|Delete|All|RequestMapping|GetMapping|PostMapping|PutMapping|DeleteMapping)\s*\(
  | \b(?:app|router|server|r|e|g|mux)\.(?:get|post|put|patch|delete|GET|POST|PUT|PATCH|DELETE|HandleFunc|Handle)\s*\(\s*['"`/]
  | \bpath\(\s*['"].*?views\.
  | \.route\(\s*"/[^"]*"\s*,\s*(?:get|post|put|patch|delete)\(        # axum
  | \#\[(?:get|post|put|patch|delete)\(\s*"/                          # actix
""")


def request_files(root: Path, files: list[str]) -> set:
    """The changed files that register a route or handle a request (read as text)."""
    out = set()
    for rel in files:
        try:
            text = (Path(root) / rel).read_text(errors="replace")[:400_000]
        except OSError:
            continue
        if ROUTE.search(text) or re.search(r"(?i)(^|/)(controllers?|routes?|handlers?|views|api|endpoints?)(/|\.)|\.controller\.\w+$", rel):
            out.add(rel)
    return out


def _called_from(root: Path, it: dict, routes: set) -> bool:
    """Whether a changed route or handler file names this read's function (a controller calling `service.getFeed`, which
    calls `repository.getFeed`): then the read is on a request path, by its name, one hop or through a same-named layer."""
    name = str(it.get("symbol") or "").split(".")[-1].split("::")[-1]
    if len(name) < 4 or not routes:
        return False
    for rel in routes:
        if rel == it["file"]:
            continue
        try:
            if re.search(rf"\b{re.escape(name)}\s*\(", (Path(root) / rel).read_text(errors="replace")[:400_000]):
                return True
        except OSError:
            continue
    return False


def specs(root: Path, found: dict, items: list[dict], st: dict, config: dict, entries: list[dict]) -> None:
    """Each new or edited read gets `detail.limit`: what grows, the budget, the expected value when one is recorded, and
    three sizes. A read where nothing grows is not asked for its sizes (said in not_checked); a read CodeCop cannot read
    keeps the ask, and the agent names what grows."""
    from . import expect as EX
    reads = [it for it in items if it["kind"] == "query" and rules.FIGURES_STATE in it.get("must_show", [])]
    if not reads:
        return
    ctx = found["ctx"]
    try:
        idx = schema_indexes(root, list(st.get("schema_globs") or []), extra=[r["path"] for r in found.get("files") or [] if r.get("path")])
    except Exception:       # noqa: BLE001 -- no indexes read: every filter reads as unindexed, said in why
        idx = {}
    in_loop = set()
    loop_sites = {m for it in items if it["kind"] == "loop" for m in (it.get("detail") or {}).get("statements") or []}
    for it in reads:
        if f"{it['file']}:{it['line']}" in loop_sites:
            in_loop.add(it["id"])
    ctx["in_loop"] = in_loop
    changed = sorted({r["path"] for r in found.get("files") or [] if r.get("read")} | {it["file"] for it in reads})
    routes = request_files(root, changed)
    ctx["request_files"] = request_files(root, sorted({it["file"] for it in reads})) | {
        it["file"] for it in reads if _called_from(root, it, routes)}
    for it in reads:
        site = (ctx.get("sites", {}).get(it["id"]) or {}).get("site") or {}
        sql = str(site.get("sql") or "")
        engine = site.get("engine") or (it.get("detail") or {}).get("engine") or "postgres"
        d = driver_of(sql, idx, engine)
        name = it.get("symbol") or it.get("what") or "this query"
        exp_v = EX.expected_for(entries, it, d, set(changed))
        ms, why = budget(it, ctx, exp_v, st)
        spec = {"name": str(name)[:80], "budget_ms": ms, "budget_why": why, "result_mb": float(st.get("query_result_mb") or rules.LIMIT_DEFAULTS["result_mb"]),
                "read_mb": read_budget(why, st), "memory_mb": rules.memory_budget(engine, st.get("query_memory_mb"))}
        gap = (it.get("detail") or {}).get("gap")
        if gap:     # the statement first (items._statement_as_sent); a partly known one still names what grows
            spec.update(read=False, gap=gap, **({"sent_how": it["detail"]["sent_how"]} if it["detail"].get("sent_how") else {}))
            if (it.get("detail") or {}).get("filled") and not d.get("unread") and not d.get("nothing"):
                spec.update(grows=d["grows"], unit=d["unit"], why=d["why"], table=d.get("table") or "", counts=d.get("counts") or "",
                            kind=d.get("kind") or "")
            else:
                spec.update(grows="", unit="the size of what grows", why="")
            if exp_v:
                spec["expected"] = {k: exp_v[k] for k in ("n", "words", "guess", "id", "what") if exp_v.get(k) not in (None, "")}
            else:
                spec["ask"] = rules.ask_words("query", name, spec.get("unit") if spec.get("grows") else
                                              "rows does it read (per tenant, per user or per call)")
            spec["sizes"] = rules.propose_sizes((exp_v or {}).get("n"), {"list": "list"}.get(spec.get("kind") or "", "rows"))
            it.setdefault("detail", {})["limit"] = spec
            continue
        if (it.get("detail") or {}).get("sent"):
            spec["sent"] = "the statement as the app sends it, given by the agent"
        if d.get("unread"):
            spec.update(grows="", unit="the size of what grows", why=d["unread"], read=False)
        elif d.get("nothing"):
            it.setdefault("not_checked", {})[rules.FIGURES_STATE] = f"nothing grows: {d['why']}"
            spec.update(nothing=True, why=d["why"])
            it.setdefault("detail", {})["limit"] = spec
            continue
        else:
            spec.update(grows=d["grows"], unit=d["unit"], why=d["why"], table=d.get("table") or "", counts=d.get("counts") or "",
                        kind=d.get("kind") or "", **({"bytes": True} if d.get("bytes") else {}))
        if exp_v:
            spec["expected"] = {k: exp_v[k] for k in ("n", "words", "guess", "id", "what") if exp_v.get(k) not in (None, "")}
        ladder = {"list": "list", "rows": "rows", "per": "rows"}.get(d.get("kind") or "", "rows")
        spec["sizes"] = rules.propose_sizes((exp_v or {}).get("n"), ladder)
        others = [t for t in (it.get("detail") or {}).get("tables") or [] if _clean(t) != spec.get("table")]
        if others:
            spec["others"] = sorted({_clean(t) for t in others})[:6]
        if not exp_v:
            spec["ask"] = rules.ask_words("query", name, spec.get("unit") or "rows")
        it.setdefault("detail", {})["limit"] = spec


def spec_line(spec: dict) -> str:
    """The row's ask in one line (rules.spec_words, shared with the server)."""
    return rules.spec_words(spec)
