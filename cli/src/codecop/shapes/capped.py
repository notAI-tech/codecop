"""A read the client cuts at its row cap, used as the whole set (shapes/__init__.py has the outcome words).

A Supabase (PostgREST) read with no `.range()` or `.limit()` the cap allows, and no `.single()`, `.maybeSingle()` or
`head: true`, returns at most `max_rows` rows (orm.notes "capped at max_rows N": the `LIMIT N` in the translated text is
the client's, not the code's) and no error: the code folds, maps, searches or walks what arrives as if it were every row.
Measured: the rows the statement returns as the client sends it, and the rows that match it without the cap, on the
sandbox's table. Equal (the cap not reached): nothing to report. Above: the sandbox gives every table the same generated
size, so whether the real table passes the cap is the question (`client_cap_needs_table_size`); with a size somebody
stated (an answer, the real catalog, a profile row a person gave) the kind ends it as a problem found or as within the cap.
The fix changes the answer on purpose: never Fixed, no same-output check.

Not a site: a walk over pages, a read whose rows the code only counts or reduces (the `count` rule plans those, with
both numbers), an equality on a unique key, a table every insert of which is one row from a request or from code no
entry point was traced to (kinds/resultset/bounds.hand_filled), a test file.

The second source of the cap is the code's own LIMIT (`code_limit`, PostgreSQL and SQLite): a literal LIMIT in the
statement (`LIMIT 50`, Django's `[:500]`), or a literal the caller one call up passes to the function's limit parameter
(`fetch_items(limit=5000)`). It is a site only when the function that gets the rows then treats them as the whole set:
(a) tests or scores them against a value from the request (a parameter of the function), (b) folds them into a number
named like a total or count, (c) writes per row (delete, update, mark). Not a site, besides the above: an OFFSET or a
page argument (a page the caller walks), a range on the ORDER BY column (a cursor; or the newest N then cut by the same
column), LIMIT 1, a read no entry point reaches. A statement it cannot run says so (statement_known_at_run_time). When
the sandbox's table holds no more rows than the LIMIT the cut cannot show there: the size question
(`code_limit_over_sandbox`), and a stated size never makes that a measured cut.
"""

from __future__ import annotations

import re

from . import candidate_for, candidates_by_site, done, site_plan, unbound
from .common import number, split_select

NO_ROWS = re.compile(r"\.(?:single|maybeSingle|csv)\s*\(|\bhead\s*:\s*true")
ASKED = re.compile(r"\.(range|limit)\s*\(([^()]*)\)")


def client_cut(s: dict) -> int | None:
    """The client's row cap when the code's own text does not ask for at most that many rows (None otherwise). A
    `.limit(n)` or `.range(a, b)` above the cap is still cut at the cap; one the code computes is taken as the code's."""
    from .reduce import client_cap
    cap = client_cap(s)
    if not cap:
        return None
    text = str(s.get("expr") or "")
    if NO_ROWS.search(text):
        return None
    for m in ASKED.finditer(text):
        n = re.fullmatch(r"\s*(\d+)\s*(?:,\s*(\d+)\s*)?(?:,.*)?", m.group(2), re.S)
        asked = None if not n else int(n.group(1)) if m.group(1) == "limit" else \
            int(n.group(2)) - int(n.group(1)) + 1 if n.group(2) else None
        if asked is None or asked <= cap:
            return None
    return cap


def plans(inventory: dict, rank: dict, cfg: dict, root=None) -> list[dict]:
    engine = rank.get("engine") or ""
    if engine not in ("postgres", "sqlite"):
        return []
    from ..kinds.resultset.bounds import hand_filled
    from . import count, reduce
    from .common import definitions
    from .keyset import _walk
    by_site, defs = candidates_by_site(rank), definitions(rank)
    out, cache = [], {}
    src, seen = _Source(root), set()
    for s in inventory.get("call_sites") or []:
        if s.get("is_test") or s.get("role") == "test" or s.get("statement") != "select" or (s.get("engine") or engine) != engine:
            continue
        cap = client_cut(s) if engine == "postgres" else None
        if cap is None and not count._code_use(s) and not reduce.code_use(s) and not reduce.client_cap(s):
            for p in _code_limit_plans(s, inventory, rank, by_site, defs, src, root):
                if (p["file"], p["line"], p["variant"]["cap"]) not in seen:     # the arms of one statement: one plan
                    seen.add((p["file"], p["line"], p["variant"]["cap"]))
                    out.append(p)
            continue
        if not cap or count._code_use(s) or reduce.code_use(s) or _walk(s):
            continue
        tables = [t.split(".")[-1].lower().replace('"', "") for t in s.get("tables") or []]
        job = job_of(s, src, inventory, root, cache) if tables else None
        # a client app writes from the browser, where no entry point is traced: an untraced one-row insert counts as by hand
        # (a sync pull reads what people add one by one over years: the size question stays)
        if not tables or ((job or {}).get("form") != "cursor" and hand_filled(root, inventory, s.get("tables") or [], untraced=True)):
            continue
        cand, synth = candidate_for(s, rank, inventory, by_site)
        if cand is None and job:
            # a job's read written word for word elsewhere too (a second app's copy): that statement's candidate
            cand = next((c for c in rank.get("candidates") or [] if c.get("baseline_sql") and not isinstance(c.get("write"), dict)
                         and c.get("original_sql") and c.get("original_sql") == s.get("sql")), None)
        if cand is None or unbound(cand):
            continue
        p = split_select(cand["baseline_sql"])
        if p is None or p["limit"] != str(cap) or p["offset"] or p["grouped"]:
            continue
        pdefs = {t: d for t, d in defs.items() if t in tables}
        if count.unique_filter(cand["baseline_sql"], pdefs):
            continue
        code_sql, full_sql = f"SELECT count(*) AS codecop_n FROM ({p['sql']}) codecop_t", f"SELECT count(*) AS codecop_n FROM (SELECT {p['cols']} {p['body']}) codecop_t"
        alone = _embeds_out(p) if job else None
        if alone:
            # a job's rows are its main table's: an embedded resource (LEFT JOIN LATERAL ... ON TRUE) adds no row and drops
            # none, and its table need not be loaded beside the main one
            body, order = alone
            tables = tables[:1]
            pdefs = {t: d for t, d in pdefs.items() if t in tables}
            code_sql = f"SELECT count(*) AS codecop_n FROM (SELECT 1 AS x {body}{order} LIMIT {cap}) codecop_t"
            full_sql = f"SELECT count(*) AS codecop_n FROM (SELECT 1 AS x {body}) codecop_t"
            job = {**job, "sql": f"SELECT 1 AS x {body}{order} LIMIT {cap}"}
        out.append(site_plan(s, "capped", tables=tables, cand=cand, synthesized=synth, defs=pdefs,
                             library=(s.get("orm") or {}).get("library") or "",
                             variant={"form": "capped_read", "cap": cap, "code_sql": code_sql, "full_sql": full_sql,
                                      **({"job": job} if job else {})}))
    sites = {str(s.get("id")): s for s in inventory.get("call_sites") or []}
    for p in out:
        s = sites.get(str(p.get("site_id")))
        if p["variant"].get("form") == "code_limit" and s is not None and not p.get("skip") and p.get("cand"):
            job = job_of(s, src, inventory, root, cache)
            if job and job["form"] == "sweep":
                p["variant"]["job"] = job
    return out


def run(sb, plan: dict, cfg: dict, profile, log) -> dict:
    from .common import params_for
    v = plan["variant"]
    params = params_for(sb, plan["cand"], profile, plan.get("defs"))
    if params is None:
        return {"skip": "sandbox_could_not_run", "error": "no value for a parameter in the sandbox's rows"}
    out = _run(sb, plan, cfg, params)
    if v.get("job") and (out.get("rows_matching") or 0) > (out.get("rows_code_gets") or 0):
        try:
            j = job_run(sb, plan, cfg, params)
        except Exception as e:      # noqa: BLE001 -- the cut is measured; the runs are said as not run
            j = {"skip": f"{type(e).__name__}: {e}"[:300]}
        out["job"] = j
        if not j.get("skip"):
            out["summary"] = job_words(v, j) + f"; each read cut at {v['cap']:,}"
    return out


def _run(sb, plan: dict, cfg: dict, params: dict) -> dict:
    v = plan["variant"]
    froz = getattr(sb, "frozen", lambda x: x)
    got, full = number(sb.rows(froz(v["code_sql"]), params)), number(sb.rows(froz(v["full_sql"]), params))
    if v.get("form") != "code_limit":
        return {"rows_code_gets": got, "rows_matching": full,
                "summary": f"the code gets {got or 0:,} of {full or 0:,} matching rows: the client cuts the read at {v['cap']:,}"}
    out = {"rows_code_gets": got, "rows_matching": full}
    if (got or 0) < v["cap"] and v.get("table_sql"):
        out["sandbox_table_rows"] = number(sb.rows(froz(v["table_sql"]), {}))
    forced = {}
    if (got or 0) < v["cap"] and (out.get("sandbox_table_rows") or 0) > v["cap"] and getattr(sb, "engine", "") == "postgres" and hasattr(sb, "_psql"):
        # the generated rows spread a tenant or a parent over many values; production has large ones (count.py does the
        # same): `bulk_share` of the table made to match the read's equality filters, in a transaction rolled back
        from ..engines.postgres import render_params
        from .common import share_setup, tx_run
        setup, forced = share_setup(sb, v["code_sql"], params, plan.get("defs") or {}, float(cfg.get("bulk_share") or 0.25))
        if setup and all(KEY_COLUMN.search(c) for c in forced.get("columns") or []):
            a, b = tx_run(sb, setup, [("rows", render_params(v["code_sql"], params)), ("rows", render_params(v["full_sql"], params))])
            got, full = number(a), number(b)
            out.update(rows_code_gets=got, rows_matching=full, forced=forced)
    elif (got or 0) < v["cap"] and (out.get("sandbox_table_rows") or 0) > v["cap"] and getattr(sb, "engine", "") == "sqlite" and getattr(sb, "conn", None):
        got2 = _share_sqlite(sb, v, params, plan.get("defs") or {}, float(cfg.get("bulk_share") or 0.25))
        if got2:
            got, full, forced = got2
            out.update(rows_code_gets=got, rows_matching=full, forced=forced)
    large = (f" (with {forced['rows']:,} of the table's {forced['of']:,} rows matching its {', '.join(forced['columns'])}, as a large one would)"
             if forced and (got or 0) >= v["cap"] else "")
    out["summary"] = (f"the code gets {got or 0:,} of {full or 0:,} matching rows{large}: its LIMIT {v['cap']:,} ({v['at']}) cuts the read, "
                      f"then it {USE_WORDS.get(v['use']['kind'], 'uses them')} ({v['use']['at']})" if (got or 0) >= v["cap"] and (full or 0) > (got or 0) else
                      f"the sandbox's table holds {out.get('sandbox_table_rows') or 0:,} rows, not more than the code's LIMIT {v['cap']:,} "
                      f"({v['at']}): the cut cannot show here; then it {USE_WORDS.get(v['use']['kind'], 'uses them')} ({v['use']['at']})"
                      if out.get("sandbox_table_rows") is not None and out["sandbox_table_rows"] <= v["cap"] else
                      f"the code gets all {got or 0:,} matching rows: its LIMIT {v['cap']:,} ({v['at']}) is not reached here")
    return out


def _share_sqlite(sb, v: dict, params: dict, defs: dict, share: float):
    """SQLite's form of common.share_setup: `share` of the main table's rows (the first by rowid) given the read's
    equality values, both counts taken, rolled back. (rows the code gets, rows that match, what was done) or None."""
    from .common import EQ_PARAM, bare, columns_of, primary_key, spelled
    m = re.search(r'\bFROM\s+([\w."`]+)', v["full_sql"].split("FROM (", 1)[-1], re.I)
    d = defs.get(bare(m.group(1))) if m else None
    if d is None:
        return None
    cols = columns_of(d)
    sets = {spelled(d, bare(ref)): params[name] for ref, name in EQ_PARAM.findall(v["full_sql"])
            if bare(ref) in cols and name in params and bare(ref) not in primary_key(d)}
    if not sets or not all(KEY_COLUMN.search(c) for c in sets):
        return None
    t = sb._q(d["name"])
    n = number(sb.rows(f"SELECT count(*) AS n FROM {t}")) or 0
    k = int(n * share)
    if k < 2:
        return None
    lit = lambda x: "NULL" if x is None else str(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else "'" + str(x).replace("'", "''") + "'"
    froz = getattr(sb, "frozen", lambda x: x)
    sb.conn.execute("BEGIN")
    try:
        # OR IGNORE: a row whose other key columns would then repeat (UNIQUE (owner_id, name)) keeps its value
        k = sb.conn.execute(f"UPDATE OR IGNORE {t} SET " + ", ".join(f'"{c}" = {lit(x)}' for c, x in sets.items())
                            + f" WHERE rowid IN (SELECT rowid FROM {t} ORDER BY rowid LIMIT {k})").rowcount
        got, full = number(sb.rows(froz(v["code_sql"]), params)), number(sb.rows(froz(v["full_sql"]), params))
    finally:
        sb.conn.execute("ROLLBACK")
    return got, full, {"table": bare(d["name"]), "rows": k, "of": n, "columns": sorted(sets)}


def outcome(plan: dict, r: dict) -> dict:
    v = plan["variant"]
    got, full = r.get("rows_code_gets"), r.get("rows_matching")
    if got is None or full is None:
        return done("sandbox_could_not_run")
    ev = dict(cap=v["cap"], rows_code_gets=got, rows_matching=full)
    j = r.get("job") or {}
    if v.get("job"):
        ev.update(job_form=v["job"]["form"], job_where=(v["job"].get("cursor") or {}).get("at") or (v["job"].get("schedule") or {}).get("evidence") or "")
    if j and not j.get("skip"):
        ev.update(job_runs=j["runs"], rows_never_processed=j.get("never"), rows_never_after_fix=j.get("never_after"),
                  rows_read_twice=j.get("twice"), job_arrivals=j.get("arrivals"))
    if v.get("form") == "code_limit" and r.get("sandbox_table_rows") is not None and got < v["cap"] and r["sandbox_table_rows"] <= v["cap"]:
        return done("code_limit_over_sandbox", **ev, sandbox_table_rows=r["sandbox_table_rows"])
    if got < v["cap"] or full <= got:
        return done("client_cap_not_reached", **ev)
    return done("client_cap_needs_table_size", **ev)


def judged(o: dict, cap: int, size: dict) -> dict:
    """The outcome with a stated size of the table (`size`: {rows, known, from}), from `client_cap_needs_table_size` (the
    sandbox showed the cut). From `code_limit_over_sandbox` a stated size within the limit ends it; one above it is
    evidence on the question, never a measured cut."""
    if o.get("reason") not in ("client_cap_needs_table_size", "code_limit_over_sandbox") or not size.get("known") or size.get("rows") is None:
        return o
    ev = {**(o.get("evidence") or {}), "table_rows": int(size["rows"]), "table_rows_from": size.get("from") or ""}
    if o["reason"] == "code_limit_over_sandbox":
        return done("client_cap_table_within", **ev) if int(size["rows"]) <= cap else {**o, "evidence": ev}
    return done("client_cap_cuts_rows" if int(size["rows"]) > cap else "client_cap_table_within", **ev)


# --------------------------------------------------------------------------- the code's own LIMIT

# one object by its key or the first of a few: LIMIT 1 or 2 (a second row tells "more than one"), or Django's 21
ONE_OBJECT = {"get", "first", "last", "latest", "earliest", "exists", "lazy_load", "findOne", "findUnique", "findFirst", "one",
              "one_or_none", "scalar_one", "single", "maybeSingle", "get_or_404", "first_or_404"}
# a part discover could not write that stands for statement text, not a value (`WHERE «filters»`, `$«n»::int[]`, a spread
# `(«*conditions»)`): the runnable form has it as TRUE, so it counts more rows than the code's read matches. An optional
# filter left out (`«optional: ...»`) is one of the statement's real forms.
RUN_TIME_TEXT = re.compile(r"(?<![=<>(,]\s)(?<![=<>(,])(?<!\bIN\s)(?<!LIKE\s)(?<!LIMIT\s)(?<!OFFSET\s)«(?!optional:)[^»]*»|«\*[^»]*»", re.I)
# the columns a large share may be given: a tenant or a parent (an owner, a project); a status or a type is not made common
KEY_COLUMN = re.compile(r"(?:^|_)id$|[a-z]Id$")
USE_WORDS = {"filter": "searches or filters them by a value from the request", "total": "reports how many there are",
             "write": "writes per row as if it had every row"}
INFRA = {"self", "cls", "conn", "connection", "db", "session", "cursor", "cur", "tx", "txn", "client", "ctx", "context",
         "request", "req", "res", "response", "next", "logger", "log", "settings", "config", "app"}
PAGING = re.compile(r"^(?:offset|skip|page|page_?no|page_?number|cursor|after|before|start|from_?row)$", re.I)
# an argument that bounds the rows by a range (on the ORDER BY column, as often as not): the newest N since a time is no cut
RANGE_ARG = re.compile(r"^(?:since|until|after|before|cursor|from_?\w*|to_?\w*|start\w*|end\w*|\w*_(?:after|before|since|until))$", re.I)
LIMIT_PARAM = re.compile(r"limit|^max_|^top_?n?$|^n$|^k$", re.I)
PY_FOR = re.compile(r"^\s*(?:async\s+)?for\s+([\w\s,()]+?)\s+in\s+(.+?):\s*$", re.S)
TS_FOR = re.compile(r"\bfor\s*\(\s*(?:const|let|var)\s+(\[[^\]]*\]|\{[^}]*\}|[\w$]+)\s+of\s+(.+?)\)\s*\{?\s*$", re.S)
CALLBACK = re.compile(r"\.\s*(?:filter|find|findIndex|findLast|some|every|forEach|map|flatMap|reduce|sort)\s*\(\s*(?:async\s+)?"
                      r"\(?\s*(\{[^}]*\}|[\w$]+)")
MATCH_CALL = re.compile(r"\.(?:includes|startswith|startsWith|endswith|endsWith|indexOf|contains|test|search|match)\s*\(|"
                        r"\b\w*(?:score|fuzzy|similar|match|rank|distance|search|contains)\w*\s*\(", re.I)
WRITE_CALL = re.compile(r"(?:\.|\b)(?:delete|remove|destroy|purge|archive|update|save|upsert|insert|mark|set_status|soft_delete)\w*\s*\(", re.I)
TOTAL_NAME = re.compile(r"\btotal\w*|\b\w*count\b|\bcount\w*|\bnum_\w+|\bn_\w+", re.I)
REQUEST = re.compile(r"\b(?:req|request)\s*\.\s*(?:query|body|params|GET|POST|query_params|args|form|json)\b|searchParams\s*\.\s*get\s*\(|"
                     r"\burl\s*\.\s*searchParams\b")


class _Source:
    """The repository's files, read once, as lines."""

    def __init__(self, root):
        from pathlib import Path
        self.root, self.cache = Path(root) if root else None, {}

    def lines(self, rel: str) -> list[str]:
        if rel not in self.cache:
            try:
                self.cache[rel] = (self.root / rel).read_text(errors="replace").split("\n") if self.root else []
            except OSError:
                self.cache[rel] = []
        return self.cache[rel]


STRING = re.compile(r"(\b[fF][rR]?|\b[rR][fF])?(\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'|`[^`]*`)")


def _blank(m) -> str:
    """A string literal's text as spaces, the code inside an f-string's or a template's `{...}` kept."""
    q = m.group(2)
    keep = m.group(1) or q[0] == "`"
    inner = re.sub(r"[^{}]+(?=\{)|(?<=\})[^{}]+|^[^{}]+$", lambda x: " " * len(x.group(0)), q[1:-1]) if keep else " " * (len(q) - 2)
    return (m.group(1) or "") + q[0] + inner + q[-1]


def _strip(line: str, lang: str) -> str:
    """The line with the text of string literals and a trailing comment blanked (the same length: offsets hold)."""
    t = STRING.sub(_blank, line)
    return re.sub(r"\s#.*$" if lang == "python" else r"\s//.*$", lambda m: " " * len(m.group(0)), t)


def _fn_range(lines: list[str], i: int, lang: str) -> tuple[int, int, int]:
    """(definition line, first body line, last body line), 0-based, of the function holding line i; (-1, -1, -1) when none."""
    from .together import FN_DEF, NOT_FN
    if lang == "python":
        ind = len(lines[i]) - len(lines[i].lstrip()) if i < len(lines) else 0
        for j in range(min(i, len(lines) - 1), -1, -1):
            m = re.match(r"^(\s*)(?:async\s+)?def\s+\w+\s*\(", lines[j])
            if not m or (len(m.group(1)) >= ind and j != i):
                if lines[j].strip() and not lines[j].lstrip().startswith(("#", ")", "@")) and j < i:
                    ind = min(ind, len(lines[j]) - len(lines[j].lstrip()))
                continue
            d, depth, k = len(m.group(1)), 0, j
            while k < len(lines):           # the signature, to its closing `):` (its `)` may sit at the def's indent)
                t = _strip(lines[k], lang)
                depth += t.count("(") + t.count("[") - t.count(")") - t.count("]")
                if depth <= 0 and t.rstrip().endswith(":"):
                    break
                k += 1
            end = k
            for n in range(k + 1, len(lines)):
                if lines[n].strip() and not lines[n].lstrip().startswith("#"):
                    if len(lines[n]) - len(lines[n].lstrip()) <= d:
                        break
                    end = n
            return (j, k + 1, end) if end >= i else (-1, -1, -1)
        return -1, -1, -1
    for j in range(min(i, len(lines) - 1), -1, -1):
        m = FN_DEF.match(lines[j])
        if not m or next(g for g in m.groups() if g) in NOT_FN:
            continue
        depth, opened = 0, False
        for n in range(j, len(lines)):
            t = _strip(lines[n], lang)
            for c in t:
                if c == "{":
                    depth, opened = depth + 1, True
                elif c == "}":
                    depth -= 1
            if opened and depth <= 0:
                if n >= i:
                    return j, j + 1, n
                break
    # no named function holds it: the callback a handler is given (`Deno.serve(async (req) => {`, `app.get('/x', (req) => {`)
    for j in range(min(i, len(lines) - 1), -1, -1):
        if not re.search(r"\(\s*(?:async\s+)?(?:\([^()]*\)|[\w$]+)\s*(?::\s*[^=]+)?=>\s*\{\s*$", _strip(lines[j], lang)):
            continue
        depth = 0
        for n in range(j, len(lines)):
            t = _strip(lines[n], lang)
            depth += t.count("{") - t.count("}")
            if depth <= 0 and n > j:
                if n >= i:
                    return j, j + 1, n
                break
    return -1, -1, -1


def _statements(lines: list[str], a: int, b: int, lang: str) -> list[tuple[int, int, str, str]]:
    """(first line, last line, text with strings blanked, raw text) of each statement in lines a..b, joined over open
    brackets."""
    out, start, depth, buf = [], None, 0, []
    for n in range(a, b + 1):
        t = _strip(lines[n], lang)
        if start is None:
            if not t.strip():
                continue
            start, buf = n, []
        buf.append(t)
        depth += t.count("(") + t.count("[") + (t.count("{") - t.count("}") if lang == "python" else 0) - t.count(")") - t.count("]")
        if depth <= 0 and not re.search(r"(?:[,\\+\-*/=]|\band|\bor|=>|\?)\s*$", t):
            out.append((start, n, "\n".join(buf), "\n".join(lines[start:n + 1])))
            start, depth = None, 0
    if start is not None:
        out.append((start, b, "\n".join(buf), "\n".join(lines[start:b + 1])))
    return out


def _param_names(lines: list[str], d: int, lang: str) -> list[str]:
    """The parameters of the definition at line d, with the names a destructured parameter binds (`({ url, params })`)."""
    return list(_params(lines, d, lang))


def _params(lines: list[str], d: int, lang: str) -> dict[str, str]:
    """{parameter: its default's text ('' when none)} of the definition at line d."""
    from .common import split_list
    text = "\n".join(_strip(ln, lang) for ln in lines[d:d + 60])
    o = text.find("(")
    close = _close(text, o) if o >= 0 else -1
    if close < 0:
        return {}
    out = {}
    for part in split_list(text[o + 1:close]):
        part = part.strip().lstrip(".*")
        if part.startswith("{"):
            out.update({n.split(":")[-1].split("=")[0].strip(): "" for n in part.strip("{} ").split("}")[0].split(",")})
            continue
        m = re.match(r"([A-Za-z_$][\w$]*)[^=]*(?:=\s*(.*))?$", part, re.S)
        if m:
            out[m.group(1)] = (m.group(2) or "").strip()
    return {n: v for n, v in out.items() if re.fullmatch(r"[A-Za-z_$][\w$]*", n)}


def _mentions(text: str, names: set[str]) -> bool:
    return any(re.search(rf"(?<![\w$.]){re.escape(n)}\b", text) for n in names)


def _assign(text: str, lang: str) -> tuple[list[str], str] | None:
    from ..discover.resultuse import PY_ASSIGN, TS_ASSIGN, TS_REASSIGN, _names
    m = PY_ASSIGN.match(text) if lang == "python" else (TS_ASSIGN.match(text) or TS_REASSIGN.match(text))
    if not m:
        return None
    return [n for n in _names(m.group(1)) if n not in ("_", "err", "error")], text[m.end():]


def whole_set_use(lines: list[str], at: int, lang: str, order_cols: set[str]) -> dict | None:
    """How the function holding 0-based line `at` (the statement, or the call that returns the capped rows) uses them as
    the whole set: {kind: filter | total | write, line (1-based), text}; None when it does not. Names are followed by
    text: those the statement assigns or iterates, those assigned from them, the items of a loop, comprehension or
    callback over them; the request's values are the function's parameters and the names assigned from them."""
    d, a, b = _fn_range(lines, at, lang)
    if d < 0:
        return None
    req = {p for p in _param_names(lines, d, lang) if p not in INFRA and not PAGING.match(p) and not LIMIT_PARAM.search(p)}
    every_stmt = _statements(lines, a, b, lang)
    for _s0, s1, text, _raw in every_stmt:
        got = _assign(text, lang) if s1 < at else None
        if got and (_mentions(got[1], req) or REQUEST.search(got[1])):
            req |= set(got[0])      # a value the function computes from the request before the read
    stmts = [st for st in every_stmt if st[1] >= at]
    if not stmts or stmts[0][0] > at:
        return None
    rows, items, counts = set(), set(), set()
    f = PY_FOR.match(stmts[0][2]) if lang == "python" else TS_FOR.search(stmts[0][2])
    got = _assign(stmts[0][2], lang)
    if f:
        items |= set(re.findall(r"[A-Za-z_$][\w$]*", f.group(1)))
    elif got:
        rows |= set(got[0])
    if not rows and not items:
        return None
    req -= rows | items
    for s0, _s1, text, raw in stmts[1:]:
        every = rows | items
        f = PY_FOR.match(text) if lang == "python" else TS_FOR.search(text)
        if f and _mentions(f.group(2), every):
            items |= set(re.findall(r"[A-Za-z_$][\w$]*", f.group(1)))
            continue
        for cb in CALLBACK.finditer(text if lang != "python" else ""):
            if _mentions(text[:cb.start()], every):
                items |= set(re.findall(r"[A-Za-z_$][\w$]*", cb.group(1)))
        for names, over in (re.findall(r"\bfor\s+([\w\s,()]+?)\s+in\s+([^\n]+?)(?=\bif\b|\bfor\b|[\])}]|$)", text) if lang == "python" else []):
            if _mentions(over, every):
                items |= set(re.findall(r"[A-Za-z_]\w*", names))
        use = _use_in(text, raw, rows | items, items, counts, req, order_cols, lang)
        if use:
            return {"kind": use, "line": s0 + 1, "text": lines[s0].strip()[:120]}
        got = _assign(text, lang)
        if got:
            names, rhs = got
            if re.fullmatch(r"\s*(?:len\s*\(\s*[\w$.]+\s*\)|[\w$.]+\s*\.\s*(?:length|size)|[\w$.]+\s*\.\s*count\s*\(\s*\))\s*;?\s*", rhs) \
                    and _mentions(rhs, rows | items):
                counts |= set(names)
            elif _mentions(rhs, rows | items):
                rows |= set(names)
                req -= set(names)       # a name that held a request value now holds rows
            elif _mentions(rhs, req) or REQUEST.search(rhs):
                req |= set(names)
    return None


def _clauses(text: str, lang: str):
    """(start, end) of the parts of a statement a test or a search sits in: the condition of an `if` (statement,
    comprehension or ternary), the arguments (and receiver) of a call that matches or scores, a callback's body."""
    for m in re.finditer(r"\b(?:if|elif|while)\b", text):
        if lang != "python":
            o = text.find("(", m.end())
            close = _close(text, o) if o >= 0 else -1
            yield (o, close + 1) if close > 0 else (m.end(), m.end() + 200)
        else:
            end = re.search(r":\s*$|\belse\b|\bfor\b|[\])}]|$", text[m.end():], re.M)
            yield m.end(), m.end() + (end.start() if end else 200)
    for m in MATCH_CALL.finditer(text):
        close = _close(text, m.end() - 1)
        recv = re.search(r"[\w$.\[\]()\"' ]+?\s*$", text[:m.start()]) if text[m.start()] == "." else None
        yield (recv.start() if recv else m.start()), (close + 1 if close > 0 else m.end() + 200)
    for m in re.finditer(r"\.\s*(?:filter|find|findIndex|findLast|some|every)\s*\(", text if lang != "python" else ""):
        close = _close(text, m.end() - 1)       # (in Python `.filter(` is an ORM's: the statement, not a test of rows)
        yield m.end(), (close if close > 0 else m.end() + 200)


def _close(text: str, at: int) -> int:
    depth = 0
    for i in range(at, len(text)):
        if text[i] in "([{":
            depth += 1
        elif text[i] in ")]}":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _use_in(text: str, raw: str, rows: set[str], items: set[str], counts: set[str], req: set[str], order_cols: set[str],
            lang: str) -> str | None:
    for a, b in _clauses(text, lang):
        c = text[a:b]
        if _mentions(c, rows) and (_mentions(c, req) or REQUEST.search(c)):
            # a range on the ORDER BY column (the newest N, then cut by the same column) keeps what the order kept
            if not any(re.search(rf"(?:\.|\[\s*[\"']|get\s*\(\s*[\"']){re.escape(c2)}\b", raw[a:b]) for c2 in order_cols):
                return "filter"
    for line in text.split("\n"):
        n = re.search(r"\blen\s*\(\s*([\w$]+)\s*\)|([\w$]+)\s*\.\s*(?:length|size)\b|\bsum\s*\([^\n]*\bfor\b[^\n]*\bin\s+([\w$]+)", line)
        counted = bool(n and next(g for g in n.groups() if g) in rows) or _mentions(line, counts)
        if counted and (TOTAL_NAME.search(line) or re.match(r"^\s*return\s+(?:len\s*\(|[\w$]+\s*\.\s*length\b)", line)):
            return "total"
        if WRITE_CALL.search(line) and _mentions(line, items):
            return "write"
    return None


def _order_cols(sql: str) -> set[str]:
    p = split_select(sql or "")
    if not p or not p["order"]:
        return set()
    return {c.split(".")[-1].strip('"`').lower() for c in re.findall(r"[\w.\"`]+", p["order"])
            if c.split(".")[-1].strip('"`').upper() not in ("ASC", "DESC", "NULLS", "FIRST", "LAST", "MIN", "MAX", "COALESCE")}


def _cursor(p: dict, order: set[str]) -> bool:
    """A range on the ORDER BY column against a value (a cursor walk)."""
    if not p.get("where"):
        return False
    w = p["body"][p["where"][0]:p["where"][1]]
    return any(re.search(rf"\b{re.escape(c)}\"?\s*(?:<|>|<=|>=)\s*(?:\{{|\$\d|\?|:\w|%s|«)", w, re.I) for c in order)


def _call_cap(lines: list[str], call_line: int, fn: str, params: list[str]) -> tuple[int, str, set] | None:
    """(the literal the call at 1-based `call_line` passes to `fn`'s limit parameter, its name, the parameters it gives);
    None when it passes none, or passes a page argument."""
    text = "\n".join(lines[call_line - 1:call_line + 15])
    m = re.search(rf"(?<![\w$]){re.escape(fn)}\s*\(", text)
    if not m:
        return None
    from .together import _call_args
    args = _call_args(text, m.end() - 1)
    pos = [a for a in args if not re.match(r"^\*{0,2}\w+\s*=(?!=)", a)]
    kw = {k: v.strip() for k, v in (re.match(r"^(\w+)\s*=(?!=)\s*(.*)$", a, re.S).groups() for a in args if re.match(r"^\w+\s*=(?!=)", a))}
    given = dict(zip(params, pos)) | kw
    if any((PAGING.match(k) or RANGE_ARG.match(k)) and str(v).strip() not in ("0", "None", "null", "undefined") for k, v in given.items()):
        return None
    for name in params:
        if LIMIT_PARAM.search(name) and re.fullmatch(r"\d[\d_]*", str(given.get(name, "")).strip()):
            return int(str(given[name]).replace("_", "")), name, set(given)
    return None


def _code_limit_plans(s: dict, inventory: dict, rank: dict, by_site: dict, defs: dict, src: _Source, root) -> list[dict]:
    from ..kinds.resultset.bounds import hand_filled
    from . import count
    lang = (s.get("language") or "").lower()
    if lang not in ("python", "typescript", "javascript", "tsx", "jsx") or not (s.get("origins") or s.get("loop_context") or int(s.get("origin_count") or 0)):
        return []       # a read no entry point reaches: nothing to say (as every other rule's no_caller)
    lang = "python" if lang == "python" else "ts"
    if str((s.get("orm") or {}).get("operation") or "") in ONE_OBJECT:
        return []       # the LIMIT an ORM adds to fetch one object (Django's `.get()` reads 21 rows to see a second)
    sql = s.get("sql") or ""
    p0 = split_select(sql)
    if p0 is None or not p0["limit"]:
        return []
    tables = [t.split(".")[-1].lower().replace('"', "") for t in s.get("tables") or []]
    order = _order_cols(sql)
    literal = bool(re.fullmatch(r"\d+", p0["limit"]))
    # a page or a cursor written in the statement; a limit passed by a caller: the call is read for a page or range argument
    if not tables or literal and (p0["offset"] and p0["offset"] != "0" or _cursor(p0, order)):
        return []
    lines = src.lines(s.get("file") or "")
    places = []         # (cap, where the cap is written, the use, plan file/line/symbol)
    if literal:
        cap = int(p0["limit"])
        use = whole_set_use(lines, int(s.get("line") or 1) - 1, lang, order) if lines and cap > 2 else None
        if use:
            places.append((cap, f"{s.get('file')}:{s.get('line')}", use, s.get("file"), s.get("line"), s.get("symbol"), set()))
    elif lines:
        d, _a, _b = _fn_range(lines, int(s.get("line") or 1) - 1, lang)
        defaults = _params(lines, d, lang) if d >= 0 else {}
        params = list(defaults)
        fn = re.sub(r"^.*[.]", "", s.get("symbol") or "")
        for u in (s.get("result_use") or {}).get("callers") or []:
            if int(u.get("hop") or 0) != 1 or not u.get("call_line") or not fn:
                continue
            cl = src.lines(u.get("file") or "")
            got = _call_cap(cl, int(u["call_line"]), fn, params) if cl else None
            if not got or got[0] <= 2:
                continue
            use = whole_set_use(cl, int(u["call_line"]) - 1, lang, order)
            # a filter the function adds only when it is given a value (`if project: q += " AND project=?"`): out of this call's form
            unset = {n for n, v in defaults.items() if v in ("None", "null", "undefined") and n not in got[2]}
            if use:
                places.append((got[0], f"{u.get('file')}:{u['call_line']}", {**use, "file": u.get("file")}, u.get("file"), u["call_line"],
                               u.get("function"), unset))
    if not places:
        return []
    out = []
    if hand_filled(root, inventory, s.get("tables") or []):
        return []
    cand, synth = candidate_for(s, rank, inventory, by_site)
    for cap, at, use, file, line, symbol, unset in places:
        use_at = f"{use.get('file') or s.get('file')}:{use['line']}"
        base = {**site_plan(s, "capped", tables=tables, library=(s.get("orm") or {}).get("library") or ""),
                "file": file, "line": line, "symbol": symbol}
        variant = {"form": "code_limit", "cap": cap, "at": at, "use": {"kind": use["kind"], "at": use_at, "text": use["text"]}}
        if cand is None or unbound(cand) or RUN_TIME_TEXT.search(sql):
            why = "statement_known_at_run_time" if RUN_TIME_TEXT.search(sql) or (cand is not None and unbound(cand)) else "no_candidate"
            out.append({**base, "skip": why, "variant": variant})
            continue
        p = split_select(cand["baseline_sql"])
        if p is None or (p["offset"] and p["offset"] != "0" and not re.search(r"\{\w+", p["offset"])):
            continue
        pdefs = {t: dd for t, dd in defs.items() if t in tables}
        if count.unique_filter(cand["baseline_sql"], pdefs):
            continue
        order_by = f" ORDER BY {p['order']}" if p["order"] else ""
        main = re.match(r"\s*FROM\s+([\w.\"`]+)", p["body"], re.I)
        body = p["body"]
        for col in sorted(unset):
            body = re.sub(rf"\s+AND\s+(?:[\w\"`]+\.)?[\"`]?{re.escape(col)}[\"`]?\s*(?:=|<>|!=|>=|<=|>|<)\s*\{{\w+:[^{{}}]+\}}", "", body, flags=re.I)
        if body != p["body"]:
            variant["left_out"] = sorted(unset)
        out.append({**base, "cand": cand, "synthesized": synth, "defs": pdefs,
                    "variant": {**variant,
                                "code_sql": f"SELECT count(*) AS codecop_n FROM (SELECT {p['cols']} {body}{order_by} LIMIT {cap}) codecop_t",
                                "full_sql": f"SELECT count(*) AS codecop_n FROM (SELECT {p['cols']} {body}) codecop_t",
                                "table_sql": f"SELECT count(*) AS codecop_n FROM {main.group(1)}" if main else ""}})
    return out


def fix_words(library: str) -> str:
    if (library or "").lower() != "supabase":
        return "read every matching row (in pages until a short page), or move what the code computes from them into the database"
    return ("a total or a sum: a database function called with .rpc(); a list: .range(from, to) in pages until a short page, "
            "with select(..., { count: 'exact' }) for the total; a search or a lookup: the filter in the query, not over the rows that arrive")


# --------------------------------------------------------------------------- a job or a sync that reads the capped rows
#
# The capped read on a repeated path: a schedule the code declares (jobwork.site_schedule: heat's schedule, a pg_cron job
# calling an edge function), or a sync pull that reads rows past an incoming cursor and hands back a new cursor from the
# clock (`timestamp: serverTime`), not from the rows it read. Forms: `sweep` (every run reads the same first N and takes
# them as every row), `cursor` (the first N past the cursor, then the cursor jumps to the clock: the rest stay behind it
# for good). Measured: the read run `job_runs` times over the sandbox's rows (cursor form: `job_arrivals` rows changed
# between runs, the clock past every stored row): rows never processed in their current version, rows read twice
# unchanged; then the fix's form the same way (pages in key order until a short page; the cursor from the last row read).

CURSOR_KEY = re.compile(r"(?i)(?<![\w.])(?:[a-z]*cursor|[a-z]*watermark|timestamp|since|checkpoint|last_?(?:pulled|synced|sync)(?:_?at)?|"
                        r"high_?water(?:_?mark)?)\s*[:=](?!=)\s*(?:await\s+)?([^,;\n}]+)")
CLOCK = re.compile(r"\bnow\b|Date\.now\(|new Date\(\s*\)|datetime\.(?:utc)?now|timezone\.now|time\.time\(|CURRENT_TIMESTAMP|"
                   r"server_?time|current_?time|\bclock\b|\w+_now\b|\w+Now\b", re.I)
# a page or a component: a list it polls is shown, not processed (the read rule's own finding)
UI_FILE = re.compile(r"\.(?:tsx|jsx|vue|svelte)$")
FROM_ROWS = re.compile(r"\b(?:rows|data|items|records|results?|batch|page)\b|length\s*-\s*1|\.at\(\s*-1|\bmax\s*\(")
RANGE_TS = re.compile(r"\.(?:gt|gte)\s*\(\s*([\w$]+|[\"'][\w.]+[\"'])\s*,\s*([^)]*)")
RANGE_SQL = re.compile(r"[\"`]?(\w+)[\"`]?\s*>=?\s*(?:«|\$\d|\?|:\w|%s|%\(\w+\)s)")


def job_of(s: dict, src: _Source, inventory: dict, root, cache: dict) -> dict | None:
    """{form: sweep | cursor, schedule | cursor} of a capped read on a repeated path; None otherwise. A scheduled read
    whose work takes rows out of its own filter (an update of a filtered column, a delete) drains run by run: None."""
    lang = "python" if (s.get("language") or "").lower() == "python" else "ts"
    lines = src.lines(s.get("file") or "")
    if not lines:
        return None
    cur = _clock_cursor(s, src, lines, lang)
    if cur:
        return {"form": "cursor", "cursor": cur}
    sql = re.sub(r"«optional:[^»]*»", "", s.get("sql") or "")
    if UI_FILE.search(s.get("file") or "") or re.search(r"«|\$\d|\?|%s", sql.split(" WHERE ", 1)[1] if " WHERE " in sql else ""):
        return None     # a page's list; or a lookup by a value of the run (an id list, one parent's rows), not the job's set
    from .. import jobwork
    if "facts" not in cache:
        from pathlib import Path
        from .. import heat
        cache["facts"] = heat.Facts(root=Path(root) if root else None)
    if not _per_row(lines, int(s.get("line") or 1) - 1, lang):
        return None
    sch = jobwork.site_schedule(s, root, cache["facts"])
    if not sch or _drains(s, inventory):
        return None
    return {"form": "sweep", "schedule": sch}


def _per_row(lines: list[str], at: int, lang: str) -> bool:
    """The function holding line `at` works through the rows the statement there gives, one by one (a loop over them,
    or over a name assigned from them; `forEach` / `map` with an async callback)."""
    d, a, b = _fn_range(lines, at, lang)
    if d < 0:
        return False
    stmts = [st for st in _statements(lines, a, b, lang) if st[1] >= at]
    got = _assign(stmts[0][2], lang) if stmts and stmts[0][0] <= at else None
    rows = set(got[0]) if got else set()
    for _s0, _s1, text, _raw in stmts[1:]:
        if not rows:
            return False
        f = PY_FOR.match(text) if lang == "python" else re.search(r"\bfor\s*\(\s*(?:const|let|var)\s+\S.*?\s+of\s+([^)]+)\)", text)
        if f and _mentions(f.group(2 if lang == "python" else 1), rows):
            return True
        if re.search(r"\.\s*(?:forEach|map|flatMap)\s*\(\s*async\b", text) and _mentions(text, rows):
            return True
        g = _assign(text, lang)
        if g and _mentions(g[1], rows):
            rows |= set(g[0])
    return False


def _clock_cursor(s: dict, src: _Source, lines: list[str], lang: str) -> dict | None:
    """{column, at, text}: the read takes rows past a value its function is given (`.gt(col, since)`, `col > $1`)
    and the function, its caller one hop up, or the function that passes it the table sets a cursor from the clock."""
    d, _a, b = _fn_range(lines, int(s.get("line") or 1) - 1, lang)
    if d < 0:
        return None
    body = "\n".join(lines[d:b + 1])
    params = set(_param_names(lines, d, lang))
    given = (s.get("orm") or {}).get("bound") or {}
    col = None
    for m in RANGE_TS.finditer(body):
        name = m.group(1).strip("\"'")
        if _mentions(m.group(2), params):
            col = given.get(name) if m.group(1)[0] not in "\"'" else name
    if col is None and " WHERE " in (s.get("sql") or ""):
        m = RANGE_SQL.search(re.sub(r"«optional:\s*", "«", s["sql"]).split(" WHERE ", 1)[1])
        col = m.group(1) if m else None
    if not col or not re.fullmatch(r"\w+", col):
        return None
    places = [(s.get("file") or "", int(s.get("line") or 1) - 1)]
    if str(given.get("") or "").isdigit():
        places.append((s.get("file") or "", int(given[""]) - 1))
    for u in (s.get("result_use") or {}).get("callers") or []:
        if int(u.get("hop") or 0) == 1 and u.get("call_line"):
            places.append((u.get("file") or "", int(u["call_line"]) - 1))
    for file, at in places:
        fl = src.lines(file)
        fd, _fa, fb = _fn_range(fl, at, lang) if fl else (-1, -1, -1)
        if fd < 0:
            continue
        text = "\n".join(fl[fd:fb + 1])
        for m in CURSOR_KEY.finditer(text):
            val = m.group(1).strip()
            line = text[text.rfind("\n", 0, m.start()) + 1:text.find("\n", m.end()) if text.find("\n", m.end()) >= 0 else None]
            if FROM_ROWS.search(val) or re.search(r"[-+]", val) or WRITE_CALL.search(line) or re.search(r"\.(?:where|filter|eq|gte?|lte?)\s*\(", line):
                continue        # a cursor from the rows read; a window (`now - 1 day`); a write or a filter, not a cursor handed on
            ln = fd + text[:m.start()].count("\n") + 1
            if ln <= at + 1:
                continue        # set before the read: a window it reads (`since = now - 1 day`), not the cursor it hands on
            fresh = CLOCK.search(val) or (re.fullmatch(r"[\w$]+", val) and re.search(
                rf"(?<![\w$.]){re.escape(val)}\b[^\n]*=\s*(?:await\s+)?[^\n]*(?:{CLOCK.pattern})", text, re.I))
            if fresh:
                return {"column": col.lower(), "at": f"{file}:{ln}", "text": fl[ln - 1].strip()[:120]}
    return None


def _drains(s: dict, inventory: dict) -> bool:
    """An UPDATE of a column the read filters on, or a DELETE, of the read's table in the same file: the work takes rows
    out of the read run by run, so the same first N do not come back."""
    tables = {bare_name(t) for t in s.get("tables") or []}
    sql = s.get("sql") or ""
    where = sql.split(" WHERE ", 1)[1] if " WHERE " in sql else ""
    cols = {c.lower() for c in re.findall(r"\"?(\w+)\"?\s*(?:=|<>|!=|<|>|\bIN\b|\bIS\b)", where, re.I)}
    for w in inventory.get("call_sites") or []:
        if w.get("file") != s.get("file") or w.get("statement") not in ("update", "delete"):
            continue
        if not tables & {bare_name(t) for t in w.get("tables") or []}:
            continue
        if w.get("statement") == "delete":
            return True
        sets = re.search(r"\bSET\b(.*?)(?:\bWHERE\b|$)", w.get("sql") or "", re.I | re.S)
        if sets and cols & {c.lower() for c in re.findall(r"\"?(\w+)\"?\s*=", sets.group(1))}:
            return True
    return False


def bare_name(t: str) -> str:
    return t.split(".")[-1].lower().replace('"', "")


def _embeds_out(p: dict) -> tuple[str, str] | None:
    """(body, ` ORDER BY ...`) of a read with its embedded resources (`LEFT JOIN LATERAL (...) AS "x" ON TRUE`, PostgREST's
    to-one and to-many embeds) left out; None when it has none, or something else still names them."""
    body, out, i = p["body"], "", 0
    names = []
    for m in re.finditer(r"\s+LEFT\s+JOIN\s+LATERAL\s*\(", body, re.I):
        if m.start() < i:
            continue
        close = _close(body, m.end() - 1)
        tail = re.match(r"\s*AS\s+(\"?[\w]+\"?)\s+ON\s+TRUE\b", body[close + 1:], re.I) if close > 0 else None
        if not tail:
            return None
        names.append(tail.group(1).strip('"'))
        out += body[i:m.start()]
        i = close + 1 + tail.end()
    if not names:
        return None
    out += body[i:]
    order = f" ORDER BY {p['order']}" if p["order"] else ""
    if any(re.search(rf"\"?{re.escape(n)}\"?\.", out + order) for n in names) or re.search(r"\bJOIN\b", out, re.I):
        return None
    return out, order


def _main(body: str) -> tuple[str, str] | None:
    """(the main table as written, the name its columns go by) of `FROM t [AS a] ...`."""
    m = re.match(r"\s*FROM\s+([\w.\"`]+)(?:\s+(?:AS\s+)?(?!(?:LEFT|RIGHT|INNER|OUTER|FULL|CROSS|JOIN|WHERE|NATURAL|LATERAL|ON|USING)\b)([\w\"`]+))?",
                 body, re.I)
    return (m.group(1), m.group(2) or m.group(1)) if m else None


def job_run(sb, plan: dict, cfg: dict, params: dict) -> dict:
    """The job's read run K times, then the fix's form K times, in one transaction that is rolled back (PostgreSQL;
    triggers off, so a changed row keeps the time it is given)."""
    import json
    from ..engines.postgres import MARK, render_params
    from .common import add_where, bare, columns_of, primary_key, spelled
    v, job = plan["variant"], plan["variant"]["job"]
    p = split_select(job.get("sql") or plan["cand"]["baseline_sql"])
    main = _main(p["body"]) if p else None
    d = (plan.get("defs") or {}).get(bare(main[0])) if main else None
    if not d or getattr(sb, "engine", "") != "postgres" or not hasattr(sb, "_psql"):
        return {"skip": "the job's runs are measured on PostgreSQL, with the table's definition"}
    pk = primary_key(d)
    if len(pk) != 1:
        return {"skip": "the table has no one-column primary key to tell rows apart"}
    runs, arrivals, cap = max(2, int(cfg.get("job_runs") or 10)), int(cfg.get("job_arrivals") or 0), int(v["cap"])
    q = lambda c: f'{main[1]}."{spelled(d, c)}"'
    t, k, kq = main[0], q(pk[0]), f'"{spelled(d, pk[0])}"'
    body = render_params(re.sub(r"«optional:[^»]*»", "TRUE", p["body"]), params)
    order = f" ORDER BY {p['order']}" if p["order"] else ""
    cursor = job["form"] == "cursor"
    col = job["cursor"]["column"] if cursor else ""
    full = f"SELECT {k}::text AS k, {q(col) + '::text' if cursor else 'NULL::text'} AS v {body}"
    n = number(sb.rows(f"SELECT count(*) AS n FROM ({full}) a")) or 0
    pages = min(int(cfg.get("walk_max_pages") or 400), 2 + (n + arrivals * runs) // max(cap, 1))
    parts = [sb.SESSION, "BEGIN;\nSET LOCAL session_replication_role = replica;\n",
             "CREATE TEMP TABLE codecop_got (k text, v text, run int);\nCREATE TEMP TABLE codecop_fix (k text, v text, run int);\n",
             f"CREATE TEMP TABLE codecop_last AS SELECT {q(col) if cursor else 'NULL::int'} AS c, {k} AS k {body} LIMIT 0;\n"]
    after = (lambda: f"(NOT EXISTS (SELECT 1 FROM codecop_last) OR ({q(col)}, {k}) > (SELECT c, k FROM codecop_last ORDER BY c DESC, k DESC LIMIT 1))") \
        if cursor else (lambda: f"(NOT EXISTS (SELECT 1 FROM codecop_last) OR {k} > (SELECT k FROM codecop_last ORDER BY k DESC LIMIT 1))")
    fix_order = f"{q(col)}, {k}" if cursor else k
    if cursor:
        typ = (columns_of(d).get(col) or "").lower()
        step = "interval '1 second'" if re.search(r"time|date", typ) else "1" if re.search(r"int|numeric|real|double|serial", typ) else ""
        if not step:
            return {"skip": f"the cursor column {col} is not a time or a number in the table's definition"}
        cq = f'"{spelled(d, col)}"'
        parts.append(f"CREATE TEMP TABLE codecop_clock AS SELECT {q(col)} AS c {body} LIMIT 0;\n")
    for r in range(1, runs + 1):
        if cursor and r > 1 and arrivals:
            # rows changed since the last run: their cursor column moves past the clock
            parts.append(f"INSERT INTO codecop_clock SELECT max({cq}) FROM {t};\n"
                         f"UPDATE {t} SET {cq} = (SELECT max(c) FROM codecop_clock) + {step} WHERE {kq} IN "
                         f"(SELECT {kq} FROM {t} ORDER BY md5({kq}::text || '{r}') LIMIT {arrivals});\n")
        since = add_where(body, f"{q(col)} > (SELECT max(c) FROM codecop_clock)") if cursor and r > 1 else body
        parts.append(f"INSERT INTO codecop_got SELECT k, v, {r} FROM (SELECT {k}::text AS k, {q(col) + '::text' if cursor else 'NULL::text'} AS v "
                     f"{since}{order} LIMIT {cap}) t;\n")
        if cursor:
            parts.append(f"INSERT INTO codecop_clock SELECT max({cq}) FROM {t};\n")     # the code's cursor: the clock
        elif r > 1:
            continue        # a sweep's fix reads every row in its first run
        for _ in range(pages):
            parts.append(f"WITH pg AS (SELECT {q(col) if cursor else 'NULL::int'} AS c, {k} AS k, {q(col) + '::text' if cursor else 'NULL::text'} AS v "
                         f"{add_where(body, after())} ORDER BY {fix_order} LIMIT {cap}), "
                         f"ins AS (INSERT INTO codecop_fix SELECT k::text, v, {r} FROM pg) INSERT INTO codecop_last SELECT c, k FROM pg;\n")
    never = lambda tb: f"(SELECT count(*) FROM ({full}) a WHERE NOT EXISTS (SELECT 1 FROM {tb} g WHERE g.k = a.k AND g.v IS NOT DISTINCT FROM a.v))"
    twice = lambda tb: f"(SELECT count(*) FROM (SELECT 1 FROM {tb} GROUP BY k, v HAVING count(*) > 1) x)"
    parts.append(f"\\echo {MARK}\nSELECT json_build_object('of', (SELECT count(*) FROM ({full}) a), 'never', {never('codecop_got')}, "
                 f"'twice', {twice('codecop_got') if cursor else 0}, 'never_after', {never('codecop_fix')}, 'twice_after', {twice('codecop_fix')});\n"
                 "ROLLBACK;\n")
    out = [c.strip() for c in sb._psql("".join(parts)).split(MARK)[1:] if c.strip()]
    got = json.loads(out[-1].splitlines()[-1]) if out else {}
    return {"form": job["form"], "runs": runs, "arrivals": arrivals if cursor else 0,
            **{k2: int(x) for k2, x in got.items() if x is not None}}


def job_words(v: dict, j: dict) -> str:
    job = v["job"]
    where = (f"cursor from the clock at {job['cursor']['at']}" if job["form"] == "cursor" else
             f"{job['schedule']['words']}, {job['schedule']['evidence']}")
    fix = "cursor from the last row read, pages to a short page" if job["form"] == "cursor" else "pages in key order to a short page"
    return (f"rows never processed: {j.get('never', 0):,} of {j.get('of', 0):,} after {j['runs']} runs ({where}"
            + (f"; {j['arrivals']} rows changed per run" if j.get("arrivals") else "") + ")"
            + (f", {j['twice']:,} read twice" if j.get("twice") else "")
            + f"; fixed form ({fix}): {j.get('never_after', 0):,}" + (f", {j['twice_after']:,} twice" if j.get("twice_after") else ""))
