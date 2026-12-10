"""Full-text search whose expression no index matches (PostgreSQL; shapes/__init__.py has the outcome words).

`to_tsvector(<cfg>, <expr>) @@ <tsquery>` is served by a GIN index only when the index was built on the same expression:
`to_tsvector('english', coalesce(body, ''))` is not served by an index on `to_tsvector('english', body)` written another
way (a LEFT() cap, another config, another column), and the planner then computes the vector of every row. One such arm
in an OR also stops the planner from using the indexes of the other arms.

Found in statement text and in the code (a SQL fragment built from same-file constants, `${NAME}` in a template, is read
with the constants put in). The query's expression is normalised (whitespace, casts, qualifiers, `coalesce(x, '')`) and
compared with every GIN index expression on the table found by the text search of the repository (`CREATE INDEX`,
also in code strings) and in the table's definition, and with every stored `tsvector` column's generating expression.
A match is not a site.

No match: a plan. When the expression can be indexed (a config given, only immutable functions, no subquery, no
parameter): the index `CREATE INDEX ... USING gin (to_tsvector(<cfg>, <expr>))` built in the sandbox, the search for a
rare word of the column measured before and after (with the statement's tenant scope made large, as the substring rule
does), the same rows, fewer pages; the insert side by the rule every index kind uses. Otherwise flagged, with the nearest
existing index expression shown beside the query's and a question for the user's agent (a stored tsvector column is the
usual fix and needs a migration).
"""

from __future__ import annotations

import difflib
import json
import os
import re
from pathlib import Path

from . import done
from .common import bare, columns_of, definitions, less, number, primary_key, split_list

TSV = re.compile(r"\bto_tsvector\s*\(", re.I)
# functions PostgreSQL marks IMMUTABLE that a text expression uses; anything else (concat, now(), a user function) is not
# indexable by rule
IMMUTABLE = {"coalesce", "left", "right", "lower", "upper", "substr", "substring", "trim", "btrim", "ltrim", "rtrim", "replace",
             "regexp_replace", "nullif", "unaccent_immutable", "translate", "md5", "repeat", "reverse", "split_part"}
CONST = re.compile(r"(?:^|\n)\s*(?:export\s+)?(?:const|let|var)\s+(\w+)\s*(?::\s*\w+\s*)?=\s*(`(?:[^`\\]|\\.)*`|'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|\d+)")
PY_CONST = re.compile(r"(?:^|\n)([A-Z_][A-Z0-9_]*)\s*(?::\s*\w+\s*)?=\s*(\"\"\"[\s\S]*?\"\"\"|'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|\d+)")
GENERATED = re.compile(r"[\"`]?(\w+)[\"`]?\s+tsvector\s+GENERATED\s+ALWAYS\s+AS\s*\(", re.I)
OWNER = re.compile(r"\b(?:ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?|CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?)([\w.\"]+)", re.I)
WORDS = {"select", "from", "where", "and", "or", "not", "null", "case", "when", "then", "else", "end", "as", "is", "in", "true", "false"}


def _close(text: str, open_at: int) -> int:
    from .substring import _balanced
    return _balanced(text, open_at)


def constants(text: str, suffix: str) -> dict[str, str]:
    """NAME -> its literal value, for module-level constants of one file (template text without its backticks)."""
    out: dict[str, str] = {}
    rx = PY_CONST if suffix == ".py" else CONST
    for m in rx.finditer(text):
        v = m.group(2)
        if v[:3] == '"""':
            v = v[3:-3]
        elif v[0] in "`'\"":
            v = v[1:-1]
        out.setdefault(m.group(1), v)
    return out


def resolve(expr: str, consts: dict[str, str], suffix: str) -> tuple[str, bool]:
    """`expr` with `${NAME}` (or `{NAME}` in Python) replaced by same-file constants; (text, every part known)."""
    rx = re.compile(r"\{(\w+)\}") if suffix == ".py" else re.compile(r"\$\{\s*(\w+)\s*\}")
    for _ in range(4):
        new = rx.sub(lambda m: consts.get(m.group(1), m.group(0)), expr)
        if new == expr:
            break
        expr = new
    return expr, not rx.search(expr)


def tsvector_calls(text: str) -> list[dict]:
    """Each `to_tsvector(...)` used in a match (`@@` right after it or right before it): {start, end, cfg, expr}."""
    out = []
    for m in TSV.finditer(text):
        end = _close(text, m.end() - 1)
        if end < 0:
            continue
        after = text[end + 1:end + 8]
        before = text[max(0, m.start() - 8):m.start()]
        if not re.match(r"\s*@@", after) and not re.search(r"@@\s*$", before):
            continue
        args = split_list(text[m.end():end])
        if len(args) == 2:
            cfg, expr = _cfg(args[0]), args[1]
        elif len(args) == 1:
            cfg, expr = "", args[0]
        else:
            continue
        out.append({"start": m.start(), "end": end + 1, "cfg": cfg, "expr": expr.strip()})
    return out


def _cfg(text: str) -> str:
    return re.sub(r"::\s*regconfig|['\"\s]", "", text or "").lower()


def norm(expr: str) -> str:
    """An expression as an index comparison sees it: no whitespace, casts, quotes or qualifiers; `coalesce(x, '')` is x."""
    s = (expr or "").lower()
    s = re.sub(r"::\s*[a-z_]+(?:\s*\[\])?", "", s)
    s = s.replace('"', "")
    s = re.sub(r"\s+", "", s)
    s = re.sub(r"(?<!['\w])[a-z_]\w*\.(?=[a-z_])", "", s)
    for _ in range(4):
        new = re.sub(r"coalesce\(([^(),]+),''\)", r"\1", s)
        if new == s:
            break
        s = new
    s = re.sub(r"^\((.*)\)$", r"\1", s)
    return s


def without_subqueries(expr: str) -> str:
    out, i = expr, 0
    while True:
        m = re.search(r"\(\s*SELECT\b", out, re.I)
        if not m:
            return out
        end = _close(out, m.start())
        if end < 0:
            return out
        out = out[:m.start()] + out[end + 1:]
        i += 1


def columns_in(expr: str) -> list[str]:
    s = re.sub(r"'(?:[^']|'')*'", " ", without_subqueries(expr))
    s = re.sub(r"\$\{[^}]*\}", " ", s)
    names = []
    for m in re.finditer(r"([A-Za-z_][\w$]*\.)?([A-Za-z_][\w$]*)", s):
        name = m.group(2)
        if name.lower() in WORDS or re.match(r"\s*\(", s[m.end():]) or re.match(r"\s*::", s[max(0, m.start() - 3):m.start() + 1]):
            continue
        if re.search(r"::\s*$", s[:m.start()]):
            continue
        names.append(name.lower())
    return list(dict.fromkeys(names))


def indexable(cfg: str, expr: str) -> str:
    """'' when `to_tsvector(cfg, expr)` can be indexed as written, else why not."""
    if not cfg:
        return "no text search configuration is given (the one-argument form depends on a setting: not immutable)"
    if re.search(r"\bSELECT\b", expr, re.I):
        return "the expression reads another row (a subquery): it cannot be indexed as written"
    if re.search(r"\$\d|\?|\$\{|%s|:\w+\b(?!:)", re.sub(r"::\s*\w+", "", expr)):
        return "the expression takes a parameter"
    fns = {f.lower() for f in re.findall(r"\b([A-Za-z_]\w*)\s*\(", expr)}
    bad = sorted(fns - IMMUTABLE)
    if bad:
        return f"{', '.join(bad)} is not immutable by rule: it cannot be indexed as written"
    return ""


# --------------------------------------------------------------------------- what the repository indexes

def known_expressions(root, tables: set[str], rank: dict) -> dict[str, list[dict]]:
    """table -> [{cfg, expr, norm, source, where}] of GIN index expressions and stored tsvector columns."""
    out: dict[str, list[dict]] = {}
    if root is not None and tables:
        from ..engines.pg_hints import index_statements
        found, dropped = index_statements(str(root), tables)
        for t, hits in found.items():
            for h in hits:
                if h.get("test") or not re.search(r"\bUSING\s+(gin|gist)\b", h["sql"], re.I):
                    continue
                name = re.search(r"INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?([\w\"]+)\s+ON\b", h["sql"], re.I)
                gone = dropped.get((name.group(1) if name else "").replace('"', "").lower())
                if gone and gone > (h.get("file", ""), h.get("line", 0)):
                    continue
                for c in _all_calls(h["sql"]):
                    out.setdefault(t, []).append({**c, "source": "index", "where": f"{h['file']}:{h['line']}",
                                                  "name": name.group(1).replace('"', "") if name else ""})
            for h in hits:      # a GIN index on a stored tsvector column: the column is what a query should match
                m = re.search(r"\bUSING\s+gin\s*\(\s*[\"`]?(\w+)[\"`]?\s*\)", h["sql"], re.I)
                if m and not h.get("test"):
                    out.setdefault(t, []).append({"cfg": "", "expr": "", "norm": "", "column": m.group(1).lower(), "source": "index",
                                                  "where": f"{h['file']}:{h['line']}"})
        for t, items in _generated(root, tables).items():
            out.setdefault(t, []).extend(items)
    for t, d in definitions(rank).items():
        if t not in tables:
            continue
        text = d.get("create_sql") or ""
        for m in GENERATED.finditer(text):
            end = _close(text, m.end() - 1)
            for c in _all_calls(text[m.end():end] if end > 0 else ""):
                out.setdefault(t, []).append({**c, "source": "stored column", "column": m.group(1).lower(), "where": "table definition"})
    return out


def _all_calls(text: str) -> list[dict]:
    out = []
    for m in TSV.finditer(text):
        end = _close(text, m.end() - 1)
        if end < 0:
            continue
        args = split_list(text[m.end():end])
        cfg, expr = (_cfg(args[0]), args[1]) if len(args) == 2 else ("", args[0] if args else "")
        out.append({"cfg": cfg, "expr": re.sub(r"\s+", " ", expr).strip(), "norm": norm(expr)})
    return out


def _generated(root, tables: set[str]) -> dict[str, list[dict]]:
    from ..engines.pg_hints import SKIP_DIRS, SOURCE, TESTISH
    out: dict[str, list[dict]] = {}
    base = Path(root)
    for folder, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        for fname in sorted(files):
            if not fname.endswith(SOURCE):
                continue
            path = Path(folder) / fname
            try:
                if path.stat().st_size > 2_000_000:
                    continue
                text = path.read_text(errors="replace")
            except OSError:
                continue
            if "tsvector" not in text.lower() or "GENERATED" not in text.upper():
                continue
            rel = str(path.relative_to(base))
            if TESTISH.search(rel):
                continue
            for m in GENERATED.finditer(text):
                owner = None
                for o in OWNER.finditer(text[:m.start()]):
                    owner = o
                t = bare(owner.group(1)) if owner else ""
                if t not in tables:
                    continue
                end = _close(text, m.end() - 1)
                for c in _all_calls(text[m.end():end] if end > 0 else ""):
                    out.setdefault(t, []).append({**c, "source": "stored column", "column": m.group(1).lower(),
                                                  "where": f"{rel}:{text.count(chr(10), 0, m.start()) + 1}"})
    return out


# --------------------------------------------------------------------------- finding the sites

def _or_arms(text: str, pos: int) -> list[str]:
    """The other arms of the OR the match at `pos` is one arm of: the column each searches, in the text's order."""
    from .substring import _group_at
    grp = _group_at(text, pos)
    if not re.search(r"\bOR\b", grp, re.I):
        return []
    out = []
    for m in re.finditer(r"(?:\b[\w\"]+\.)?[\"`]?(\w+)[\"`]?\s+(?:I?LIKE|@@|~~\*?|=)\s", grp, re.I):
        c = m.group(1).lower()
        if c not in WORDS and c not in out:
            out.append(c)
    return out


def scan(root, inventory: dict) -> list[dict]:
    """Each full-text match: {file, line, cfg, expr, known (all parts resolved), or_arms, site_id?, tables?, engine?}."""
    found, seen = [], set()

    def add(file, line, c, text, known, **extra):
        key = (file, line, c["cfg"], norm(c["expr"]))
        if key in seen:
            return
        seen.add(key)
        found.append({"file": file, "line": line, "cfg": c["cfg"], "expr": re.sub(r"\s+", " ", c["expr"]).strip(), "known": known,
                      "or_arms": _or_arms(text, c["start"]), **extra})

    for s in inventory.get("call_sites") or []:
        if s.get("is_test") or s.get("statement") != "select":
            continue
        sql = s.get("sql") or ""
        for c in tsvector_calls(sql):
            add(s.get("file"), s.get("line"), c, sql, "«" not in c["expr"], site_id=s.get("id"), engine=s.get("engine") or "",
                tables=[bare(t) for t in s.get("tables") or []])
    if root is None:
        return found
    from .substring import _files
    root = Path(root)
    for p in _files(root):
        try:
            text = p.read_text(errors="replace")
        except OSError:
            continue
        if "to_tsvector" not in text.lower():
            continue
        consts = None
        rel = str(p.relative_to(root))
        for c in tsvector_calls(text):
            if consts is None:
                consts = constants(text, p.suffix)
            expr, known = resolve(c["expr"], consts, p.suffix)
            add(rel, text.count("\n", 0, c["start"]) + 1, {**c, "expr": expr}, text, known)
    return found


def _table_for(hit: dict, defs: dict, known: dict, inventory: dict) -> tuple[str | None, str]:
    cols = columns_in(hit["expr"])
    if not cols:
        return None, "no column in the expression"
    having = [t for t, d in defs.items() if set(cols) <= set(columns_of(d))]
    if not having:
        return None, f"no loaded table has {', '.join(cols)}"
    indexed = [t for t in having if known.get(t)]
    own = [t for t in hit.get("tables") or [] if t in having]
    if len(own) == 1:
        return own[0], "the statement's table"
    if len(indexed) == 1:
        return indexed[0], "the table whose full-text indexes name these columns"
    same = [bare(t) for s in inventory.get("call_sites") or [] if s.get("file") == hit["file"] for t in s.get("tables") or []]
    near = [t for t in dict.fromkeys(same) if t in having]
    if near:
        return near[0], "a table the same file reads"
    if len(having) == 1:
        return having[0], "the only loaded table with the columns"
    return None, "several loaded tables have the columns"


def plans(inventory: dict, rank: dict, cfg: dict, root=None) -> list[dict]:
    engine = rank.get("engine") or ""
    hits = scan(root, inventory)
    if not hits:
        return []
    defs = definitions(rank)
    wanted = {t for t, d in defs.items() for h in hits if set(columns_in(h["expr"])) <= set(columns_of(d)) and columns_in(h["expr"])}
    known = known_expressions(root, wanted, rank)
    file_engine = {}
    for s in inventory.get("call_sites") or []:
        if s.get("engine"):
            file_engine.setdefault(s.get("file"), s["engine"])
    groups: dict[tuple, dict] = {}
    out = []
    for h in hits:
        eng = h.get("engine") or file_engine.get(h["file"]) or engine
        if eng and eng != "postgres":
            continue        # to_tsvector is PostgreSQL's
        table, basis = _table_for(h, defs, known, inventory)
        if table is None:
            continue        # no table to compare with: nothing said (the indexes cannot be known)
        have = known.get(table) or []
        n = norm(h["expr"])
        if any(k.get("norm") and k["norm"] == n and (k["cfg"] or "") == (h["cfg"] or "") for k in have):
            continue        # an index (or a stored column) has this expression
        key = (table, n)        # the arms of one search that differ only in the config are one finding
        g = groups.get(key)
        if g is None:
            g = groups[key] = {"rule": "fulltext", "file": h["file"], "line": h["line"], "symbol": f"{table}: to_tsvector",
                               "engine": eng, "tables": [table], "column": ",".join(columns_in(h["expr"])), "table_basis": basis,
                               "cfg": h["cfg"], "expr": h["expr"], "places": [], "site_id": h.get("site_id"), "known": h["known"]}
            out.append(g)
        g["places"].append({"file": h["file"], "line": h["line"], **({"site_id": h["site_id"]} if h.get("site_id") else {})})
        if h["cfg"] != g["cfg"] and h["cfg"] not in g.setdefault("other_cfgs", []):
            g["other_cfgs"].append(h["cfg"])
            g["or_arms"] = (g.get("or_arms") or "") + f"; also searched with the config '{h['cfg']}' at {h['file']}:{h['line']}"
        if h.get("or_arms") and not (g.get("or_arms") or "").strip("; ").startswith("one arm"):
            g["or_arms"] = (_arms_words(h["or_arms"], table, have, root, columns_in(h["expr"])) + (g.get("or_arms") or "")).strip("; ")
    for g in out:
        have = known.get(g["tables"][0]) or []
        near = _nearest(g, have)
        g["indexed"] = [f"{k['source']} {k.get('name') or k.get('column') or ''} at {k['where']}: "
                        + (f"to_tsvector('{k['cfg']}', {k['expr']})" if k.get("expr") else f"column {k.get('column')}") for k in have][:6]
        if near:
            g["nearest"] = {"expression": f"to_tsvector('{near['cfg']}', {near['expr']})" if near["cfg"] else f"to_tsvector({near['expr']})",
                            "at": near["where"], "source": near["source"]}
        query = f"to_tsvector('{g['cfg']}', {g['expr']})" if g["cfg"] else f"to_tsvector({g['expr']})"
        g["notes"] = [f"query: {query}"] + ([f"nearest index: {g['nearest']['expression']} ({g['nearest']['at']})"] if near else
                                             ["no full-text index on the table was found"]) + \
                     ([g["or_arms"]] if g.get("or_arms") else [])
        g["places"] = g["places"][:20]
        if not g.pop("known"):
            g["skip"] = "statement_known_at_run_time"
            continue
        why = indexable(g["cfg"], g["expr"])
        if why or (g["engine"] or engine) != "postgres":
            g["skip"], g["why"] = "fulltext_flag_only", why or "not a PostgreSQL run"
            g["fix"] = ("index the expression the query computes, or store the vector in a tsvector column the query matches "
                        "(`col @@ query`) and index that column")
            g["check"] = (f"Should {g['file']}:{g['line']} match an indexed tsvector instead of computing one per row of "
                          f"{g['tables'][0]}? " + (f"The nearest index is {g['nearest']['expression']}." if near else
                                                    "No full-text index on the table was found."))
            continue
        d = defs[g["tables"][0]]
        from .substring import SCOPE_COLUMNS, insert_limit
        sql_on_table = [s.get("sql") or "" for s in inventory.get("call_sites") or [] if g["tables"][0] in [bare(t) for t in s.get("tables") or []]]
        scope = next((c for c in SCOPE_COLUMNS if c in columns_of(d) and any(re.search(rf"\b{c}\s*=", x, re.I) for x in sql_on_table)), None)
        limit, limit_from = insert_limit(g["tables"][0], inventory, cfg, root)
        g.update(scope=scope, pk=primary_key(d), table_name=d["name"], max_insert_ratio=limit, max_insert_ratio_from=limit_from,
                 index_expr=f"to_tsvector('{g['cfg']}'::regconfig, {strip_qualifiers(g['expr'])})")
    return out


def _arms_words(arms: list[str], table: str, have: list[dict], root, mine: list[str]) -> str:
    others = [a for a in arms if a not in mine]
    if not others:
        return ""
    idx_text = ""
    if root is not None:
        from ..engines.pg_hints import index_statements
        found, _ = index_statements(str(root), {table})
        idx_text = " ".join(h["sql"].lower() for h in found.get(table, []) if not h.get("test"))
    served = [a for a in others if re.search(rf"\b{re.escape(a)}\b", idx_text)]
    if not served:
        return f"one arm of an OR with {', '.join(others)}"
    return (f"one arm of an OR whose other arms have indexes ({', '.join(served)}): while this arm needs every row, the planner "
            f"cannot use those indexes either")


def _nearest(g: dict, have: list[dict]) -> dict | None:
    best, score = None, 0.0
    n = norm(g["expr"])
    for k in have:
        if not k.get("norm"):
            continue
        s = difflib.SequenceMatcher(None, n, k["norm"]).ratio() + (0.2 if k["cfg"] == g["cfg"] else 0)
        if s > score:
            best, score = k, s
    return best


def strip_qualifiers(expr: str) -> str:
    out, quote = [], ""
    i = 0
    while i < len(expr):
        ch = expr[i]
        if quote:
            out.append(ch)
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch == "'":
            quote = ch
            out.append(ch)
            i += 1
            continue
        m = re.match(r"[A-Za-z_]\w*\.(?=[A-Za-z_\"])", expr[i:])
        if m and (i == 0 or not re.match(r"[\w.]", expr[i - 1])):
            i += m.end()
            continue
        out.append(ch)
        i += 1
    return "".join(out)


# --------------------------------------------------------------------------- the sandbox

def run(sb, plan: dict, cfg: dict, profile, log) -> dict:
    from .common import tx_run
    from .substring import _insert_cost
    if getattr(sb, "engine", "") != "postgres" or not hasattr(sb, "_psql"):
        return {"skip": "fulltext_flag_only"}
    t = sb._q(plan["table_name"])
    vec = plan["index_expr"]
    n_rows = number(sb.rows(f"SELECT count(*) AS n FROM {t}")) or 0
    order = ", ".join(f'"{c}"' for c in plan.get("pk") or []) or "ctid"
    src = strip_qualifiers(plan["expr"])
    got = sb.rows(f"SELECT x::text AS n FROM (SELECT {src} AS x FROM {t} ORDER BY {order} LIMIT 400) s "
                  f"WHERE x IS NOT NULL ORDER BY md5(x::text) LIMIT 12")
    words: list[str] = []
    for r in got:
        for w in re.findall(r"[A-Za-z]{5,}", str(r.get("n") or "")):
            if w.lower() not in words:
                words.append(w.lower())
    words = words[:max(int(cfg.get("substring_needles") or 16), 1)]
    cfgname = plan["cfg"].replace("'", "''")
    match = lambda w: f"{vec} @@ plainto_tsquery('{cfgname}', '{w}')"
    counts = [(int(number(sb.rows(f"SELECT count(*) AS n FROM {t} WHERE {match(w)}")) or 0), w) for w in words]
    hits = sorted(c for c in counts if c[0] > 0)
    if not hits:
        return {"skip": "substring_no_needle"}
    matched, word = hits[0]
    share = float(cfg.get("substring_max_match_share") or 0)
    if share > 0 and n_rows and matched > share * n_rows:
        return {"skip": "substring_needle_not_selective", "needles": [{"needle": x, "rows": n} for n, x in counts[:8]], "table_rows": n_rows}
    where, setup, forced = [], "", None
    if plan.get("scope"):
        top = sb.rows(f'SELECT "{plan["scope"]}"::text AS v FROM {t} WHERE "{plan["scope"]}" IS NOT NULL GROUP BY 1 ORDER BY count(*) DESC LIMIT 1')
        if top:
            v = "'" + str(top[0]["v"]).replace("'", "''") + "'"
            where.append(f'"{plan["scope"]}"::text = {v}')
            k = int(n_rows * float(cfg["bulk_share"]))
            setup = f'UPDATE {t} SET "{plan["scope"]}" = {v} WHERE ctid IN (SELECT ctid FROM {t} ORDER BY {order} LIMIT {k});\nANALYZE {t};\n'
            forced = {"rows": k, "of": n_rows, "columns": [plan["scope"]]}
    where.append(match(word))
    cols = ", ".join(f'"{c}"' for c in plan.get("pk") or []) or "*"
    sql = f"SELECT {cols} FROM {t} WHERE " + " AND ".join(where)
    runs = max(int(cfg["runs"]), 1)
    rows0, before = tx_run(sb, setup, [("rows", sql), ("explain", sql)], runs)
    idx = f"codecop_fts_{plan['tables'][0]}"[:60]
    ddl = [f"CREATE INDEX {idx} ON {t} USING gin (({vec}))"]
    out = {"needle": word, "sql": sql, "setup": ddl, "forced": forced}
    try:
        sb.apply_setup(ddl)
        rows1, after = tx_run(sb, setup, [("rows", sql), ("explain", sql)], runs)
        out["insert"] = _insert_cost(sb, t, f"({vec})", int(cfg["trigram_insert_rows"]), opclass="")
    finally:
        sb.undo_setup(ddl)
    key = lambda rows: sorted(json.dumps(r, sort_keys=True, default=str) for r in rows)
    out.update(before=before, after=after, same_rows=key(rows0) == key(rows1), matched=len(rows0), table_rows=n_rows)
    out["summary"] = (f"{word!r}: {out['matched']} of {n_rows:,} rows; read {before['read_bytes']:,} -> {after['read_bytes']:,} B; "
                      f"insert x{(out.get('insert') or {}).get('ratio')}" + (f"; {forced['rows']:,} rows made one {plan['scope']}" if forced else ""))
    return out


def outcome(plan: dict, r: dict) -> dict:
    b, a = r.get("before") or {}, r.get("after") or {}
    if not b.get("ok") or not a.get("ok"):
        return done("sandbox_could_not_run", error=(b.get("error") or a.get("error") or "")[:200])
    ins = r.get("insert") or {}
    ev = {"read_bytes": [b.get("read_bytes"), a.get("read_bytes")], "read_rows": [b.get("read_rows"), a.get("read_rows")],
          "duration_ms": [b.get("duration_ms"), a.get("duration_ms")], "matched": r.get("matched"), "table_rows": r.get("table_rows"),
          "insert_ratio": ins.get("ratio"), "insert_ms": [ins.get("without_ms"), ins.get("with_ms")], "index": (r.get("setup") or [None])[-1],
          "notes": plan.get("notes") or []}
    if not r.get("same_rows"):
        return done("fulltext_rows_differ", **ev)
    if not less(b, a, True):
        return done("fulltext_reads_no_less", **ev)
    ev["insert_limit"] = plan.get("max_insert_ratio")
    if ins.get("ratio") is None or ins["ratio"] > float(plan.get("max_insert_ratio") or 1.5):
        return done("fulltext_costs_inserts", trade_off=True, **ev)
    if plan.get("or_arms"):
        return done("fulltext_or_other_arms", or_arms=plan["or_arms"], **ev)
    return done("fulltext_index_verified", **ev)
