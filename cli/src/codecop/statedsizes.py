"""Real table sizes a person gives, so a finding's worth is judged at real rows instead of a guess. CodeCop connects to
no database for this: the person runs one read-only catalog query (QUERIES, `codecop learn sizes --query`) and gives
its output, or states sizes by hand.

Where sizes come from, the first that names a table wins:
  1. `codecop learn expect <table> --rows N` (an expect learning, a person's own number),
  2. codecop.toml `[sizes]`: `"schema.table" = rows`, by hand,
  3. the stored catalog listing: `<learnings dir>/table_sizes.json` (`codecop learn sizes <file>`; a hosted scan gets the
     repository's setting `database.table_sizes` written there by the runner).
A real catalog a scan pulled itself (`codecop db pull`) beats all three. A size stays per repository: later scans and
`codecop report` reuse it.

The stored document: {schema_version, engine, source, updated, tables: {name: rows}}. A name is matched by its last
part, lower case (worth.short); two schemas with one table name keep the larger size, the cautious one for a verdict
of "negligible". A table the catalog has never counted (PostgreSQL reltuples -1, a ClickHouse table with no row count)
is left out, never read as empty.
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

FILE = "table_sizes.json"
STATED = "stated size"          # the basis words of every size from here (worth.judge_statement says them)
KNOWN = ("real catalog", STATED)
MAX_TABLES = 20_000             # [sizes_input] max_tables: entries kept from one listing (the largest first)
NAME = re.compile(r"[A-Za-z0-9_.$\-]{1,200}\Z")

# One read-only query each: catalog statistics only, no table data. The output is the JSON document `learn sizes` reads.
QUERIES = {
    "postgres": (
        "SELECT json_build_object('engine', 'postgres', 'source', 'pg_class.reltuples', 'tables', coalesce(json_object_agg(name, n), '{}'::json))\n"
        "FROM (SELECT ns.nspname || '.' || coalesce(parent.relname, c.relname) AS name,\n"
        "             CASE WHEN bool_and(c.reltuples < 0) THEN NULL ELSE sum(greatest(c.reltuples, 0))::bigint END AS n\n"
        "      FROM pg_class c JOIN pg_namespace ns ON ns.oid = c.relnamespace\n"
        "      LEFT JOIN pg_inherits i ON i.inhrelid = c.oid LEFT JOIN pg_class parent ON parent.oid = i.inhparent\n"
        "      WHERE c.relkind = 'r' AND ns.nspname NOT IN ('pg_catalog', 'information_schema') AND ns.nspname NOT LIKE 'pg_toast%'\n"
        "      GROUP BY 1) t;"),
    "clickhouse": (
        "SELECT concat('{\"engine\": \"clickhouse\", \"source\": \"system.tables.total_rows\", \"tables\": {',\n"
        "  arrayStringConcat(groupArray(concat('\"', database, '.', name, '\": ', toString(total_rows))), ', '), '}}')\n"
        "FROM system.tables\n"
        "WHERE database NOT IN ('system', 'INFORMATION_SCHEMA', 'information_schema') AND total_rows IS NOT NULL AND NOT is_temporary\n"
        "FORMAT TSVRaw"),
}
RUN = {"postgres": "psql \"$DATABASE_URL\" -At -f table_sizes.sql > table_sizes.json",
       "clickhouse": "clickhouse-client --queries-file table_sizes.sql > table_sizes.json"}


def short(name) -> str:
    return str(name or "").replace('"', "").replace("`", "").split(".")[-1].lower()


def _rows(v) -> int | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        n = float(str(v).replace(",", "").replace("_", "").strip())
    except ValueError:
        return None
    return int(n) if n >= 0 and n == n and n < 1e15 else None


def parse(text: str, max_tables: int = MAX_TABLES) -> dict:
    """The tables of a pasted listing: {tables, unknown, refused, engine, source}. Takes the query's JSON (or any JSON
    object of name -> rows, or {tables: {...}}), else lines `name rows` split by |, tab, comma or spaces (psql -A, CSV,
    a hand list). A header, a blank line and a name that is not a table name are skipped and counted (`refused`)."""
    text = (text or "").strip().lstrip("﻿")
    raw: dict = {}
    engine = source = ""
    try:
        doc = json.loads(text) if text.startswith("{") else None
    except ValueError:
        doc = None
    if isinstance(doc, dict):
        engine, source = str(doc.get("engine") or "")[:20], str(doc.get("source") or "")[:80]
        raw = doc["tables"] if isinstance(doc.get("tables"), dict) else {k: v for k, v in doc.items() if k not in (
            "engine", "source", "updated", "schema_version")}
    else:
        for line in text.splitlines():
            parts = [p.strip().strip('"') for p in re.split(r"\s*[|\t,]\s*|\s+", line.strip()) if p.strip()]
            if len(parts) >= 2:
                raw[parts[0]] = parts[-1] if len(parts) == 2 else parts[1]
            elif parts:
                raw[parts[0]] = False       # a name alone (a header, a ruler): not read
    tables, unknown, refused = {}, [], 0
    for name, v in raw.items():
        name = str(name).strip().strip('"').replace('"."', ".")
        if not NAME.match(name):
            refused += 1
            continue
        n = _rows(v)
        if n is None:
            if v is not False and v is None or str(v).strip() in ("", "-1", "?", "null", "NULL", "\\N"):
                unknown.append(name)
            else:
                refused += 1        # a header line (`relname | reltuples`) or a value that is not a count
            continue
        tables[name] = n
    if len(tables) > max_tables:
        keep = sorted(tables, key=lambda k: -tables[k])[:max_tables]
        refused += len(tables) - max_tables
        tables = {k: tables[k] for k in keep}
    return {"tables": tables, "unknown": sorted(unknown), "refused": refused, "engine": engine, "source": source}


def _dir(root: Path | None, out_dir: Path | None) -> Path:
    from .learnings import Store
    return Store(root, out_dir).dir


def stored(directory: Path) -> dict:
    """The stored listing in a learnings directory ({} when none)."""
    try:
        doc = json.loads((Path(directory) / FILE).read_text())
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) and isinstance(doc.get("tables"), dict) else {}


def save(directory: Path, got: dict, replace: bool = False) -> tuple[Path, dict]:
    """Merge a parsed listing into the stored one (a table named again takes the new count; `replace`: start over)."""
    old = {} if replace else stored(directory)
    tables = {**(old.get("tables") or {}), **got["tables"]}
    doc = {"schema_version": 1, "engine": got.get("engine") or old.get("engine") or "", "source": got.get("source") or old.get("source") or "",
           "updated": date.today().isoformat(), "tables": dict(sorted(tables.items()))}
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    (d / FILE).write_text(json.dumps(doc, indent=1) + "\n")
    return d / FILE, doc


def load(root: Path | None, out_dir: Path | None, config: dict | None = None) -> dict[str, tuple[int, str]]:
    """short table name -> (rows, basis words) of every stated size (module docstring for the order)."""
    out: dict[str, tuple[int, str]] = {}

    def put(name, rows, basis, force=False):
        n = _rows(rows)
        if n is None or not NAME.match(str(name)):
            return
        k = short(name)
        if force or k not in out or (out[k][1] == basis and n > out[k][0]):
            out[k] = (n, basis)
    doc = stored(_dir(root, out_dir))
    try:
        from .learnings import Store
        also = Store(root, out_dir).also
        if not doc and also is not None:
            doc = stored(also)      # the repository's committed notes, when the out dir is elsewhere
    except Exception:       # noqa: BLE001
        pass
    for name, rows in (doc.get("tables") or {}).items():
        put(name, rows, f"{STATED} (catalog listing{', ' + doc['source'] if doc.get('source') else ''}, {doc.get('updated') or 'undated'})")
    cfg_basis = f"{STATED} (codecop.toml [sizes])"
    for name, rows in ((config or {}).get("sizes") or {}).items():
        if not isinstance(rows, dict):
            put(name, rows, cfg_basis, force=(out.get(short(name)) or (0, ""))[1] != cfg_basis)
    try:
        from . import learnings as L
        st = L.reader(root, out_dir) or L.Store(root, out_dir)
        for key, e in L.expects(st.entries()).items():
            put(key, (e.get("value") or {}).get("rows"), f"{STATED} (learning {e['id']}, {e.get('updated', '')[:10]})", force=True)
    except Exception:       # noqa: BLE001 -- notes that cannot be read leave the other sizes
        pass
    return out


def plausible(plausible: dict[str, tuple[int, str]], stated: dict[str, tuple[int, str]] | None) -> dict[str, tuple[int, str]]:
    """The sizes worth weighs with: a stated size replaces a profile estimate, never the real catalog's count."""
    out = dict(plausible or {})
    for t, v in (stated or {}).items():
        if (out.get(t) or (0, ""))[1] != "real catalog":
            out[t] = v
    return out


def known(basis: str | None) -> bool:
    return bool(basis) and str(basis).startswith(KNOWN)


def coverage(findings: list[dict], suggestions: list[dict] | None = None) -> dict:
    """Of the tables whose findings had their worth weighed (statement findings with evidence.worth, advisor suggestions
    with a worth), how many had a stated or real size: {tables, stated, assumed: [table], findings_assumed, words}."""
    judged: dict[str, bool] = {}
    assumed_findings = 0
    rows = [((f.get("outcome") or {}).get("evidence") or {}).get("worth") for f in findings or []]
    for s in suggestions or []:
        v = s.get("verdict") if isinstance(s.get("verdict"), dict) else s.get("outcome") if isinstance(s.get("outcome"), dict) else {}
        rows.append((v.get("evidence") or {}).get("worth"))
    for m in rows:
        if not isinstance(m, dict) or not m.get("table"):
            continue
        k = known(m.get("plausible_from"))
        judged[m["table"]] = judged.get(m["table"], False) or k
        assumed_findings += 0 if k else 1
    n, s = len(judged), sum(1 for v in judged.values() if v)
    return {"tables": n, "stated": s, "assumed": sorted(t for t, v in judged.items() if not v), "findings_assumed": assumed_findings,
            "words": f"worth judged from stated sizes for {s} of {n} tables" if n else ""}


def ask_line(cov: dict, engine: str, min_findings: int) -> str:
    """One line asking for real sizes when the worth of at least `min_findings` findings assumed a table's size."""
    if not cov or cov.get("findings_assumed", 0) < max(int(min_findings), 1):
        return ""
    prefix = f"Estimates for {cov['findings_assumed']} measured fixes used assumed sizes for {len(cov['assumed'])} tables. "
    if engine not in QUERIES:
        return prefix + "Supply row counts as a JSON object mapping table names to counts with `codecop learn sizes table_sizes.json`."
    return (prefix + f"Get the read-only catalog query with `codecop learn sizes --query {engine}`. "
            "Import its output with `codecop learn sizes table_sizes.json`.")


def summary(data: dict, adv: dict | None, root: Path | None) -> dict | None:
    """findings.json `worth_sizes`: coverage() over the statement findings and every engine's advisor suggestions, and the
    ask line (`[report] ask_sizes_min_findings`, default 3)."""
    sugg = [s for d in ((adv or {}).get("engines") or {}).values() if isinstance(d, dict) for s in d.get("table_suggestions") or []]
    cov = coverage(data.get("findings") or [], sugg)
    if not cov["tables"]:
        return None
    from .cli import load_config
    n = ((load_config(root) if root else {}).get("report") or {}).get("ask_sizes_min_findings", 3)
    return {**cov, "ask": ask_line(cov, str(data.get("engine") or ""), n)}


def console_lines(ws: dict | None) -> list[str]:
    if not ws:
        return []
    return [ws["words"][:1].upper() + ws["words"][1:] + (f". {ws['ask']}" if ws.get("ask") else ".")]


def html_line(ws: dict | None) -> str:
    import html
    return f"<p class=muted>{html.escape(console_lines(ws)[0])}</p>" if ws else ""
