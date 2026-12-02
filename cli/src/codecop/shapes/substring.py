"""Substring search: `col ILIKE '%x%'`, `col LIKE '%x%'`, `lower(col) LIKE '%x%'` (and the ORM spellings that make them:
SQLAlchemy `.ilike(f"%{q}%")` / `.contains(q)`, Django `__icontains`, Prisma `contains:`, Drizzle `ilike(col, `%${q}%`)`, a
`'%' || $1 || '%'` in SQL text, a parameter built as `"%" + q + "%"`). A leading wildcard cannot use a btree index: every
row of the filtered set is read. On PostgreSQL a trigram GIN index (pg_trgm) serves it.

Found in the statement text of call sites and, because these predicates are often added by a helper or an optional
branch the statement text does not carry, in the code itself (one plan per searched table and column, every place listed).

Proof (PostgreSQL): a needle of four characters taken from a row of the column, the search with the statement's tenant
scope (`project_id = <its most common value>` when the table has such a column and a statement filters on it), measured
without and with `CREATE INDEX ... USING gin (<col> gin_trgm_ops)`: the same rows (hash), fewer pages read; then the
insert side: `trigram_insert_rows` rows inserted into a copy of the table without and with the index (fastupdate off, so
the index's whole cost is paid at insert time, not later in a vacuum). Over the insert limit every index kind uses (`[bench]
insert_cost_max_time_ratio`, weighed by how busy the table is with inserts; `trigram_max_insert_ratio` overrides it) it is a
trade-off. The needle is the rarest of `substring_needles` windows taken from several places in the column's values; when even
it matches more than `substring_max_match_share` of the searched rows, the search proves nothing and is not judged.
SQLite and ClickHouse sites are flagged only (ClickHouse's ngram skip index is the scenarios' rule).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from . import done
from .common import bare, columns_of, definitions, less, number, primary_key

EXTS = {".py": "python", ".go": "go", ".ts": "typescript", ".tsx": "typescript", ".js": "javascript", ".mjs": "javascript",
        ".java": "java", ".kt": "kotlin", ".rb": "ruby", ".rs": "rust", ".ex": "elixir"}
SKIP_DIRS = {"node_modules", "vendor", ".git", "dist", "build", "target", ".venv", "venv", "__pycache__", ".next", "coverage",
             "tests", "test", "__tests__", "testdata", "fixtures", "migrations", "e2e"}
SCOPE_COLUMNS = ("project_id", "tenant_id", "workspace_id", "organization_id", "org_id", "team_id", "account_id", "projectid",
                 "organizationid", "workspaceid", "tenantid")
COL = r"(?:lower\s*\(\s*(?P<lc>[\w.\"`]+)\s*\)|(?P<c>[\w.\"`]+))"
# SQL text: <col> [NOT] ILIKE|LIKE <rhs>
SQL_LIKE = re.compile(COL + r"\s*(?:::\s*text\s*)?\s+(?P<op>I?LIKE|~~\*?)\s+(?P<rhs>'%'\s*\|\||CONCAT\s*\(\s*'%'|'%[^']*%'|\?|\$\d+|@\w+|:\w+|«[^»]*»|%s|\{\w+:[^}]*\})", re.I)
# a value with a leading wildcard built in the code around the call
WILD = re.compile(r"""f["']%\{|["']%["']\s*\+|`%\$\{|%%%s%%|["']%["']\s*\|\||concat\(\s*["']%|["']%["']\s*\.\s*\$|\$"%\{""", re.I)
ORM = [
    # SQLAlchemy: <x>.<col>.ilike(...) / .like(...) / .contains(...)
    re.compile(r"(?P<q>[\w]+)(?:\.c)?\.(?P<c>\w+)\s*\.\s*(?P<op>ilike|like|icontains|contains)\s*\((?P<arg>[^)\n]*)"),
    # Django: name__icontains=
    re.compile(r"\b(?P<c>[a-z_]\w*)__(?P<op>icontains|contains)\s*="),
    # Prisma: col: { contains: q[, mode: 'insensitive'] }
    re.compile(r"\b(?P<c>\w+)\s*:\s*\{\s*(?P<op>contains)\s*:"),
    # Drizzle / Kysely: ilike(table.col, `%${q}%`), where('col', 'ilike', ...)
    re.compile(r"\b(?P<op>ilike|like)\s*\(\s*(?P<q>\w+)\.(?P<c>\w+)\s*,(?P<arg>[^)\n]*)"),
    re.compile(r"\.where\s*\(\s*[\"'`](?:(?P<q>\w+)\.)?(?P<c>\w+)[\"'`]\s*,\s*[\"'`](?P<op>ilike|like)[\"'`]\s*,(?P<arg>[^)\n]*)", re.I),
]


def _files(root: Path, max_bytes: int = 1_500_000):
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for f in files:
            ext = os.path.splitext(f)[1]
            if ext not in EXTS or re.search(r"(?:^test_|_test\.|\.test\.|\.spec\.|_spec\.)", f):
                continue
            p = Path(dirpath) / f
            try:
                if p.stat().st_size <= max_bytes:
                    yield p
            except OSError:
                continue


def _wild_near(lines: list[str], i: int, span: int = 12) -> bool:
    lo, hi = max(0, i - span), min(len(lines), i + 3)
    return any(WILD.search(lines[j]) for j in range(lo, hi))


def _arg_wild(arg: str, lines: list[str], i: int) -> bool:
    """The ORM call's argument starts with a wildcard: written there, or a name assigned one a few lines up."""
    if WILD.search(arg) or re.search(r"""^\s*f?["'`]%""", arg):
        return True
    name = re.match(r"\s*([A-Za-z_]\w*)\s*$", arg)
    if name:
        rx = re.compile(rf"\b{re.escape(name.group(1))}\s*(?::[^=]+)?=\s*(.*)")
        for j in range(max(0, i - 15), i + 1):
            m = rx.search(lines[j])
            if m and (WILD.search(m.group(1)) or re.match(r"""f?["'`]%""", m.group(1).strip())):
                return True
    return False


def scan(root, inventory: dict) -> list[dict]:
    """Places that search a column for a substring: {file, line, column, qualifier, op, lower, from}."""
    found = []
    seen = set()
    # statement text of call sites
    for s in inventory.get("call_sites") or []:
        if s.get("is_test") or s.get("statement") not in ("select", "update", "delete"):
            continue
        sql = s.get("sql") or ""
        for m in SQL_LIKE.finditer(sql):
            col = (m.group("lc") or m.group("c") or "").replace('"', "").replace("`", "")
            rhs = m.group("rhs")
            if col.upper() in ("NOT", "AND", "OR", "WHERE") or re.match(r"^\d", col):
                continue
            wild = rhs.startswith("'%") or rhs.upper().startswith("CONCAT")
            if not wild and root is not None:
                lines = _lines(root, s.get("file"))
                wild = bool(lines) and _wild_near(lines, int(s.get("line") or 1) - 1, 25)
            if not wild:
                continue
            key = (s.get("file"), s.get("line"), col.lower())
            if key not in seen:
                seen.add(key)
                found.append({"file": s.get("file"), "line": s.get("line"), "column": col.split(".")[-1].lower(),
                              "qualifier": col.split(".")[-2].lower() if "." in col else "", "op": m.group("op").upper(),
                              "lower": bool(m.group("lc")), "from": "statement", "site_id": s.get("id"), "sql": sql,
                              "engine": s.get("engine") or "", "tables": [bare(t) for t in s.get("tables") or []]})
    if root is None:
        return found
    root = Path(root)
    for p in _files(root):
        try:
            text = p.read_text(errors="replace")
        except OSError:
            continue
        if not re.search(r"like|contains", text, re.I):
            continue
        rel = str(p.relative_to(root))
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if len(line) > 2000:
                continue
            hits = []
            for m in SQL_LIKE.finditer(line):
                if not re.search(r"[\"'`]", line):
                    continue
                rhs = m.group("rhs")
                if rhs.startswith("'%") or rhs.upper().startswith("CONCAT") or _wild_near(lines, i):
                    col = (m.group("lc") or m.group("c") or "").replace('"', "").replace("`", "")
                    if col.upper() in ("NOT", "AND", "OR", "WHERE", "SELECT") or not re.match(r"^[A-Za-z_]", col):
                        continue
                    hits.append((col.split(".")[-1].lower(), col.split(".")[-2].lower() if "." in col else "", m.group("op").upper(), bool(m.group("lc")), "code_sql"))
            for rx in ORM:
                for m in rx.finditer(line):
                    op = m.group("op").lower()
                    arg = m.groupdict().get("arg") or ""
                    if op in ("ilike", "like") and not _arg_wild(arg, lines, i):
                        continue
                    if op in ("contains", "icontains") and rx is ORM[0] and p.suffix not in (".py", ".pyi"):
                        continue        # SQLAlchemy is Python: `ref.current.contains(node)`, `set.contains(x)` are not SQL
                    if op == "contains" and rx is ORM[0] and not re.match(r"\s*[\w\"'f]", arg):
                        continue
                    if op == "contains" and rx is ORM[2] and "mode" not in " ".join(lines[i:i + 3]) and p.suffix not in (".ts", ".tsx", ".js"):
                        continue
                    q = (m.groupdict().get("q") or "").lower()
                    hits.append((m.group("c").lower(), q, "ILIKE" if op in ("ilike", "icontains") or "insensitive" in " ".join(lines[i:i + 3]) else "LIKE",
                                 False, "orm"))
            for col, q, op, low, src in hits:
                key = (rel, i + 1, col)
                if key in seen:
                    continue
                seen.add(key)
                found.append({"file": rel, "line": i + 1, "column": col, "qualifier": q, "op": op, "lower": low, "from": src})
    return found


_LINES: dict = {}


def _lines(root, file) -> list[str]:
    key = (str(root), file)
    if key not in _LINES:
        try:
            _LINES[key] = (Path(root) / file).read_text(errors="replace").splitlines()
        except (OSError, TypeError):
            _LINES[key] = []
    return _LINES[key]


def _table_for(hit: dict, defs: dict, inventory: dict) -> tuple[str | None, str]:
    col = hit["column"]
    having = [t for t, d in defs.items() if col in columns_of(d)]
    if not having:
        return None, "no loaded table has the column"
    if hit.get("tables"):
        own = [t for t in hit["tables"] if t in having]
        if len(own) == 1:
            return own[0], "the statement's table"
    q = (hit.get("qualifier") or "").lower()
    if q:
        stem = re.sub(r"(model|entity|schema|table|record|row|s)$", "", q)
        for t in having:
            if t == q or t.rstrip("s") == stem or t.startswith(stem) and len(stem) >= 3:
                return t, f"named by {q}"
    same = [bare(t) for s in inventory.get("call_sites") or [] if s.get("file") == hit["file"] for t in s.get("tables") or []]
    near = [t for t in dict.fromkeys(same) if t in having]
    if len(near) >= 1:
        return near[0], "a table the same file reads" + (" (first of several)" if len(near) > 1 else "")
    if len(having) == 1:
        return having[0], "the only loaded table with the column"
    return None, "several loaded tables have the column"


def insert_limit(table: str, inventory: dict | None, cfg: dict, root=None) -> tuple[float, str]:
    """(the insert-time ratio over which a trigram index is a trade-off, where it comes from): the shapes setting when it
    is set, else the rule every index kind uses: `[bench] insert_cost_max_time_ratio`, loosened or tightened by how busy
    the table is with inserts (worth.write_class / insert_limit, `[blockers]` factors)."""
    own = float(cfg.get("trigram_max_insert_ratio") or 0)
    if own > 0:
        return own, "[shapes] trigram_max_insert_ratio"
    from .. import worth, writecost
    from ..blockers import settings_of
    conf: dict = {}
    if root is not None:
        try:
            from ..cli import load_config
            conf = load_config(Path(root)) or {}
        except Exception:       # noqa: BLE001 -- the defaults then
            conf = {}
    base = float(writecost.settings_of(conf.get("bench"))["insert_cost_max_time_ratio"])
    bset = settings_of(conf.get("blockers"))
    wc = worth.write_class(table, inventory, None, "postgres", None, bset)
    return worth.insert_limit(base, wc, bset), f"[bench] insert_cost_max_time_ratio {base:g}; {wc.get('words') or wc.get('class')}"


def pick_needle(values: list[str], count, cfg: dict) -> tuple[str | None, int, list]:
    """The rarest needle (four letters or digits that stand together) of up to `substring_needles` windows taken from the
    start, the middle and the end of each alphanumeric run of the values; `count(needle)` gives its matching rows.
    Returns (needle or None when none matches, its rows, every (rows, needle) counted)."""
    k = int(cfg.get("trigram_min_len") or 3) + 1
    cands: list[str] = []
    for v in values:
        for run in re.findall(r"[A-Za-z0-9]{%d,}" % (k + 1), str(v or "")):
            for i in (1, (len(run) - k) // 2, len(run) - k):
                w = run[i:i + k]
                if len(w) == k and w not in cands:
                    cands.append(w)
    cands = cands[:max(int(cfg.get("substring_needles") or 16), 1)]
    counts = [(int(count(x) or 0), x) for x in cands]
    hits = sorted(c for c in counts if c[0] > 0)
    return (hits[0][1], hits[0][0], counts) if hits else (None, 0, counts)


def plans(inventory: dict, rank: dict, cfg: dict, root=None) -> list[dict]:
    engine = rank.get("engine") or ""
    hits = scan(root, inventory)
    defs = definitions(rank)
    file_engine = {}
    for s in inventory.get("call_sites") or []:
        if s.get("engine"):
            file_engine.setdefault(s.get("file"), s["engine"])
    groups: dict[tuple, dict] = {}
    unplaced = []
    for h in hits:
        eng = h.get("engine") or file_engine.get(h["file"]) or engine
        table, basis = _table_for(h, defs, inventory)
        if table is None:
            unplaced.append({**h, "why": basis, "engine": eng})
            continue
        key = (table, h["column"], h["lower"] or h["op"] == "ILIKE")
        g = groups.setdefault(key, {"table": table, "column": h["column"], "op": "ILIKE" if h["op"] in ("ILIKE", "~~*") else "LIKE",
                                    "lower": h["lower"], "places": [], "table_basis": basis, "engine": eng})
        g["places"].append({k: h.get(k) for k in ("file", "line", "from", "site_id")})
    out = []
    for (table, col, _ci), g in groups.items():
        first = g["places"][0]
        limit, limit_from = insert_limit(table, inventory, cfg, root)
        plan = {"rule": "substring", "file": first["file"], "line": first["line"], "symbol": f"{table}.{col}", "engine": g["engine"],
                "tables": [table], "column": col, "op": g["op"], "lower": g["lower"], "places": g["places"][:20],
                "table_basis": g["table_basis"], "max_insert_ratio": limit, "max_insert_ratio_from": limit_from,
                "site_id": next((p["site_id"] for p in g["places"] if p.get("site_id")), None)}
        if g["engine"] and engine and g["engine"] != engine:
            plan["skip"] = "other_engine_run" if g["engine"] in ("postgres", "clickhouse") else "substring_flag_only"
        elif (g["engine"] or engine) != "postgres":
            plan["skip"] = "substring_flag_only"
        else:
            d = defs[table]
            sql_on_table = [s.get("sql") or "" for s in inventory.get("call_sites") or [] if table in [bare(t) for t in s.get("tables") or []]]
            scope = next((c for c in SCOPE_COLUMNS if c in columns_of(d) and any(re.search(rf"\b{c}\s*=", x, re.I) for x in sql_on_table)), None)
            plan.update(scope=scope, pk=primary_key(d), table_name=d["name"])
        out.append(plan)
    for h in unplaced[:50]:
        out.append({"rule": "substring", "file": h["file"], "line": h["line"], "symbol": h["column"], "engine": h.get("engine") or "",
                    "tables": [], "column": h["column"], "skip": "substring_no_column" if (h.get("engine") or engine) == "postgres" else "substring_flag_only",
                    "why": h["why"], "places": [{k: h.get(k) for k in ("file", "line", "from")}]})
    return out


def run(sb, plan: dict, cfg: dict, profile, log) -> dict:
    from .common import tx_run
    if getattr(sb, "engine", "") != "postgres" or not hasattr(sb, "_psql"):
        return {"skip": "substring_flag_only"}
    t = sb._q(plan["table_name"])
    col = '"' + plan["column"] + '"'
    expr = f"lower({col})" if plan.get("lower") else col
    n_rows = number(sb.rows(f"SELECT count(*) AS n FROM {t}")) or 0
    order0 = ", ".join(f'"{c}"' for c in plan.get("pk") or []) or "ctid"
    k0 = max(1, int(n_rows * float(cfg["bulk_share"]))) if plan.get("scope") else n_rows
    # four letters or digits that stand together in a value of the column (what a person types into a search box), taken
    # from the rows the search will see (the share made one scope below); the rarest of a few that match at all
    got = sb.rows(f"SELECT x::text AS n FROM (SELECT {col} AS x FROM {t} ORDER BY {order0} LIMIT {k0}) s "
                  f"WHERE x IS NOT NULL AND x::text ~ '[A-Za-z0-9]{{5,}}' ORDER BY md5(x::text) LIMIT 12")
    values = [(r["n"].lower() if plan.get("lower") else r["n"]) for r in got if r.get("n")]
    op0 = "ILIKE" if plan["op"] == "ILIKE" and not plan.get("lower") else "LIKE"
    needle, matched, counts = pick_needle(values, lambda x: number(sb.rows(f"SELECT count(*) AS n FROM {t} WHERE {expr} {op0} '%{x}%'")), cfg)
    if not counts:
        return {"skip": "substring_no_needle"}
    share = float(cfg.get("substring_max_match_share") or 0)
    if needle is None or (share > 0 and n_rows and matched > share * n_rows):
        # a needle that matches (nearly) every row reads the table either way: no verdict on the index can come from it
        return {"skip": "substring_needle_not_selective", "needles": [{"needle": x, "rows": n} for n, x in counts[:8]],
                "table_rows": n_rows, "max_match_share": share}
    where, setup, forced = [], "", None
    if plan.get("scope"):
        top = sb.rows(f'SELECT "{plan["scope"]}"::text AS v FROM {t} WHERE "{plan["scope"]}" IS NOT NULL GROUP BY 1 ORDER BY count(*) DESC LIMIT 1')
        if top:
            v = "'" + str(top[0]["v"]).replace("'", "''") + "'"
            where.append(f'"{plan["scope"]}"::text = {v}')
            # a large tenant: `bulk_share` of the rows in the searched scope (rolled back after each measurement)
            k = int(n_rows * float(cfg["bulk_share"]))
            order = ", ".join(f'"{c}"' for c in plan.get("pk") or []) or "ctid"
            setup = (f'UPDATE {t} SET "{plan["scope"]}" = {v} WHERE ctid IN (SELECT ctid FROM {t} ORDER BY {order} LIMIT {k});\nANALYZE {t};\n')
            forced = {"rows": k, "of": n_rows, "columns": [plan["scope"]]}
    op = "ILIKE" if plan["op"] == "ILIKE" and not plan.get("lower") else "LIKE"
    where.append(f"{expr} {op} '%{needle}%'")
    cols = ", ".join(f'"{c}"' for c in plan.get("pk") or []) or "*"
    sql = f"SELECT {cols} FROM {t} WHERE " + " AND ".join(where)
    runs = max(int(cfg["runs"]), 1)
    rows0, before = tx_run(sb, setup, [("rows", sql), ("explain", sql)], runs)
    idx = f"codecop_trgm_{plan['tables'][0]}_{plan['column']}"[:60]
    ddl = ["CREATE EXTENSION IF NOT EXISTS pg_trgm", f"CREATE INDEX {idx} ON {t} USING gin ({expr} gin_trgm_ops)"]
    out = {"needle": needle, "sql": sql, "setup": ddl, "forced": forced}
    try:
        sb.apply_setup(ddl)
        rows1, after = tx_run(sb, setup, [("rows", sql), ("explain", sql)], runs)
        out["insert"] = _insert_cost(sb, t, expr, int(cfg["trigram_insert_rows"]))
    finally:
        sb.undo_setup(ddl)
    key = lambda rows: sorted(json.dumps(r, sort_keys=True, default=str) for r in rows)
    out["before"], out["after"] = before, after
    out["same_rows"] = key(rows0) == key(rows1)
    out["matched"] = len(rows0)
    out["table_rows"] = n_rows
    out["summary"] = (f"{needle!r}: {out['matched']} of {n_rows:,} rows; read {before['read_bytes']:,} -> {after['read_bytes']:,} B; "
                      f"insert x{(out.get('insert') or {}).get('ratio')}"
                      + (f"; {forced['rows']:,} rows made one {plan['scope']}" if forced else ""))
    return out


def _insert_cost(sb, table: str, expr: str, n: int) -> dict:
    """ms to insert n of the table's rows into an empty copy with the table's own indexes, without and with the trigram
    index as production would build it (GIN's defaults), plus the flush of GIN's pending list that a vacuum or a full
    list would pay later: the index's whole insert side."""
    import json as _json
    from ..engines.postgres import MARK
    script = (sb.SESSION + "BEGIN;\nCREATE TEMP TABLE codecop_ins (LIKE " + table + " INCLUDING DEFAULTS INCLUDING INDEXES) ON COMMIT DROP;\n"
              f"\\echo {MARK}\nEXPLAIN (ANALYZE, FORMAT JSON) INSERT INTO codecop_ins SELECT * FROM {table} LIMIT {n};\n"
              "TRUNCATE codecop_ins;\n"
              f"CREATE INDEX codecop_ins_trgm ON codecop_ins USING gin ({expr} gin_trgm_ops);\n"
              f"\\echo {MARK}\nEXPLAIN (ANALYZE, FORMAT JSON) INSERT INTO codecop_ins SELECT * FROM {table} LIMIT {n};\n"
              f"\\echo {MARK}\nEXPLAIN (ANALYZE, FORMAT JSON) SELECT gin_clean_pending_list('codecop_ins_trgm'::regclass);\n"
              "ROLLBACK;\n")
    try:
        chunks = [c.strip() for c in sb._psql(script).split(MARK)[1:] if c.strip()]
        ms = [float(_json.loads(c)[0]["Execution Time"]) for c in chunks]
    except Exception as e:      # noqa: BLE001 -- the insert side could not be measured: said, not guessed
        return {"error": f"{type(e).__name__}: {e}"[:200]}
    if len(ms) != 3:
        return {"error": "no insert measurement"}
    total = ms[1] + ms[2]
    return {"rows": n, "without_ms": round(ms[0], 3), "with_ms": round(total, 3), "insert_ms": round(ms[1], 3), "pending_flush_ms": round(ms[2], 3),
            "ratio": round(total / ms[0], 2) if ms[0] else None}


def outcome(plan: dict, r: dict) -> dict:
    b, a = r.get("before") or {}, r.get("after") or {}
    if not b.get("ok") or not a.get("ok"):
        return done("sandbox_could_not_run", error=(b.get("error") or a.get("error") or "")[:200])
    ins = r.get("insert") or {}
    ev = {"read_bytes": [b.get("read_bytes"), a.get("read_bytes")], "read_rows": [b.get("read_rows"), a.get("read_rows")],
          "duration_ms": [b.get("duration_ms"), a.get("duration_ms")], "matched": r.get("matched"), "table_rows": r.get("table_rows"),
          "insert_ratio": ins.get("ratio"), "insert_ms": [ins.get("without_ms"), ins.get("with_ms")], "index": r.get("setup", [None])[-1]}
    if not r.get("same_rows"):
        return done("trigram_rows_differ", **ev)
    if not less(b, a, True):
        return done("trigram_reads_no_less", **ev)
    ev["insert_limit"] = plan.get("max_insert_ratio")
    if ins.get("ratio") is None or ins["ratio"] > float(plan.get("max_insert_ratio") or 1.5):
        return done("trigram_costs_inserts", **ev)
    return done("trigram_index_verified", **ev)
