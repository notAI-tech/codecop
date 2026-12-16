"""Stage 3, size: the data profile.

The agent proposes row counts and per-column distributions from the code and
docs. The developer reviews and edits profile.json before anything is generated:
the CLI never silently picks a scale.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, engines, sizes
from .agent import AgentRunner, billing
from .rank import _fill, load_prompt, load_schema

GENERATOR_FIELDS = ("distinct", "distribution", "prefix", "values", "min", "max", "days_back", "avg_len", "value", "sql",
                    "null_fraction", "pinned") + tuple(k for k in sizes.SIZE_FIELDS if k not in ("size_evidence", "size_estimate",
                                                                                                 "mean_bytes", "compress_ratio", "width_by_age"))
AGENT_ESTIMATE = "agent estimate"
REAL_CATALOG = "real catalog"
FILLER_MIN_BYTES = 16       # a real column the agent did not describe is generated at its real size from this mean up
FILLER_MIN_BYTES_POSTGRES = 64      # PostgreSQL: only the wide ones; a short text column may be an enum-like value with a rule
STRING_TYPE = re.compile(r"^(?:Nullable\(|LowCardinality\()*(?:String|FixedString)|^Array\((?:Nullable\(|LowCardinality\()*String|"
                         r"^(?:text|character varying|varchar|json|jsonb|bytea)\b", re.I)


def build_prompt(rank: dict, facts=None, db_sizes: bool = True, expect: dict | None = None, notes=None) -> str:
    """`expect`: table key -> a person's expect learning (learnings.expects); `notes`: tables -> the learnings block."""
    def note(t: dict) -> str:
        real = facts.table_note(rank["engine"], t["name"], sizes=db_sizes) if facts and t.get("source") == "real catalog" else ""
        given = _expected(t["name"], expect)
        if not real:
            return f"\nexpected rows given by a person: {given['value']['rows']:,} (use it)" if given and not (facts and facts.rows(rank["engine"], t["name"])) else ""
        widths = facts.column_sizes(rank["engine"], t["name"]) if db_sizes else {}
        top = sorted(widths.items(), key=lambda kv: -kv[1]["mean_bytes"])[:8]
        wide = ("\nreal mean uncompressed bytes per value: " + ", ".join(f"{n} {v['mean_bytes']:,.0f}" for n, v in top)
                + ". These means are applied for you; still give `content`, `typical_bytes` and `large_bytes`, which decide the spread.") if top else ""
        return f"\n{real} (these are facts: use this row count){wide}"
    tables = "\n\n".join(
        f"### {t['name']}{' (definition assembled from evidence, not copied)' if t.get('inferred') else ''}{note(t)}\n```sql\n{t['create_sql'].strip()}\n```"
        for t in rank["table_definitions"]
    )
    blocks = []
    for c in rank["candidates"]:
        params = ", ".join(f"{k} = {v!r}" for k, v in c["params"].items()) or "(none)"
        variants = "\n".join(
            f"variant ({v['kind']}): {v.get('change', '')}\n```sql\n{v['sql'].strip()}\n```" for v in c["variants"] if v["kind"] == "rewrite"
        )
        blocks.append(
            f"### {c['finding']}: {c['title']}\n{c['site']['file']}:{c['site']['line']}\n"
            f"parameters: {params}\n```sql\n{c['baseline_sql'].strip()}\n```\n{variants}".rstrip()
        )
    eng = engines.get(rank["engine"])
    prompt = _fill(load_prompt(eng.profile_prompt), {
        "sizes": load_prompt("profile_sizes"),
        "engine": eng.label,
        "engine_version": rank["engine_version"],
        "tables": tables or "(none)",
        "candidates": "\n\n".join(blocks) or "(none)",
    })
    empty = [c["finding"] for c in rank["candidates"] if c["finding"] in (rank.get("empty_reads") or [])]
    if empty:
        prompt += ("\nThe previous sandbox run returned no rows for " + ", ".join(empty[:30]) +
                   ". Trace those bindings through the application, serializers and fixtures. "
                   "Check time units, overlapping ranges and join keys. Preserve intentional empty cases. "
                   "Use plausible data supported by the source, and document uncertainty.")
    block = notes({t["name"].split(".")[-1] for t in rank["table_definitions"]}) if notes else ""
    return prompt + ("\n" + block if block else "")


def _expected(name: str, expect: dict | None) -> dict | None:
    if not expect:
        return None
    from .learnings import tkey
    return expect.get(tkey(name))


def apply_expect(table: dict, expect: dict | None) -> dict:
    """A person's expected row count (an `expect` learning) when the real catalog gave none. Never over the real count."""
    e = _expected(table["name"], expect)
    if e and table.get("rows_evidence") != REAL_CATALOG and (e.get("value") or {}).get("rows"):
        table.update(rows=int(e["value"]["rows"]), rows_basis=f"given by you (learning {e['id']}, {e['updated']})",
                     rows_confidence="high", rows_evidence="user")
    return table


def clean_column(col: dict) -> dict:
    """Drop the generator fields the agent left null, so the file is easy to read and edit."""
    out = {"name": col["name"], "kind": col["kind"]}
    for key in GENERATOR_FIELDS:
        if col.get(key) not in (None, [], ""):
            out[key] = col[key]
    out["source"] = col.get("source", "")
    out["confidence"] = col.get("confidence", "low")
    return out


def guess_content(name: str, ratio: float | None) -> str:
    """A content kind for a real column nobody described, from how it compresses and what it is called."""
    low = name.lower()
    if ratio is not None and ratio < 1.8:
        return "ciphertext"
    if any(w in low for w in ("messages", "conversation")):
        return "llm_messages"
    if any(w in low for w in ("json", "payload", "metadata", "arguments", "params", "headers", "event", "config", "raw")):
        return "json"
    return "text"


def apply_sizes(table: dict, engine: str, facts) -> dict:
    """Real column sizes override the agent's estimates, which fill what the catalog lacks; each column says which it was.

    A real mean replaces the estimated one and the estimate is kept beside it (`size_estimate`), so the two can be
    compared. A real string column the agent did not list is added at its real size: it is never read by a candidate,
    but it is part of the row, and row width decides how many rows a granule (ClickHouse) or a page (PostgreSQL) holds."""
    apply_real_sizes(table, engine, facts)
    apply_age_widths(table, engine, facts)
    return table


def apply_real_sizes(table: dict, engine: str, facts, text_only: bool = False) -> list[dict]:
    """The size part of `apply_sizes`; safe to run again on a profile (`codecop profile --refresh-facts`): a column that
    already has the real mean gets the newer one, the agent's first estimate is kept, and a column added for its width
    is not added twice. `text_only`: only text columns, the ones generated from a size, are touched (a refresh leaves
    keys and timestamps as they were). Returns one record per text column whose size changed or that was added:
    {column, mean_bytes, added}."""
    widths = facts.column_sizes(engine, table["name"]) if facts else {}
    described = {c["name"] for c in table["columns"]}
    changed = []
    for c in table["columns"]:
        if text_only and c.get("kind") != "text":
            continue
        if any(c.get(k) for k in ("typical_bytes", "large_bytes")) and c.get("size_evidence") not in (REAL_CATALOG, sizes.REAL_PARTITIONS):
            c["size_evidence"] = AGENT_ESTIMATE
        real = widths.get(c["name"])
        if not real:
            continue
        estimate = sizes.mean_bytes(c) if c.get("size_evidence") not in (REAL_CATALOG, sizes.REAL_PARTITIONS) else None
        if estimate is None and c.get("kind") == "text" and c.get("avg_len") and "size_estimate" not in c:
            estimate = float(c["avg_len"])
        if estimate and "size_estimate" not in c:
            c["size_estimate"] = {"mean_bytes": round(estimate, 1), "typical_bytes": c.get("typical_bytes"), "large_bytes": c.get("large_bytes")}
        if c.get("mean_bytes") != real["mean_bytes"] and c.get("kind") == "text":
            changed.append({"column": c["name"], "mean_bytes": real["mean_bytes"], "added": False})
        c["mean_bytes"] = real["mean_bytes"]
        if real.get("compress_ratio"):
            c["compress_ratio"] = real["compress_ratio"]
        if c.get("size_evidence") != sizes.REAL_PARTITIONS:
            c["size_evidence"] = REAL_CATALOG
        if c.get("kind") == "text" and not c.get("content"):
            c["content"] = guess_content(c["name"], real.get("compress_ratio"))
    for name, real in widths.items():
        least = FILLER_MIN_BYTES if engine == "clickhouse" else FILLER_MIN_BYTES_POSTGRES
        if name in described or real["mean_bytes"] < least or real.get("default_kind") in ("MATERIALIZED", "ALIAS", "EPHEMERAL"):
            continue
        if not STRING_TYPE.match(real.get("type") or ""):
            continue
        table["columns"].append({
            "name": name, "kind": "text", "content": guess_content(name, real.get("compress_ratio")), "mean_bytes": real["mean_bytes"],
            **({"compress_ratio": real["compress_ratio"]} if real.get("compress_ratio") else {}),
            "source": "real catalog: the column's size. The profile did not describe it; it is here because it is part of the row's width.",
            "confidence": "high", "evidence": REAL_CATALOG, "size_evidence": REAL_CATALOG, "filler": True})
        changed.append({"column": name, "mean_bytes": real["mean_bytes"], "added": True})
    return changed


def apply_age_widths(table: dict, engine: str, facts, settings: dict | None = None) -> list[dict]:
    """Where the real catalog has column sizes per partition and the partitions are periods of time, a text column
    whose width changes with age gets `width_by_age`, and says so in `size_evidence`.

    The table's mean stays what the catalog says; the bands say how it is spread over time, so recent rows are
    generated at their real width. Returns what was applied or left, one record per column the catalog has bands for:
    {column, applied, bands | reason}. Safe to run again on a profile: earlier bands are replaced.
    `settings`: the `[profile]` table of codecop.toml (width_bands, width_band_tolerance)."""
    settings = settings or {}
    for c in table["columns"]:
        if c.pop("width_by_age", None) is not None and c.get("size_evidence") == sizes.REAL_PARTITIONS:
            c["size_evidence"] = REAL_CATALOG
    if not facts or engine != "clickhouse" or not hasattr(facts, "width_by_age"):
        return []
    found = facts.width_by_age(engine, table["name"], int(settings.get("width_bands") or sizes.WIDTH_BANDS),
                               float(settings.get("width_band_tolerance") or sizes.BAND_TOLERANCE))
    by_name = {c["name"]: c for c in table["columns"]}
    out = []
    for name, w in found.items():
        c, when = by_name.get(name), by_name.get(w["column"])
        if c is None or c.get("kind") != "text" or not c.get("mean_bytes"):
            continue            # not generated from a size: nothing to spread
        if when is None or when.get("kind") not in ("timestamp", "expr"):
            # an `expr` column is taken as the time it is named for: the generator reads its age from the row only when
            # the table's column is a date or time type (datagen.insert_statements)
            out.append({"column": name, "applied": False,
                        "reason": f"the profile does not generate {w['column']} as a timestamp, so rows have no age to follow"})
            continue
        c["width_by_age"] = w
        c["size_evidence"] = sizes.REAL_PARTITIONS
        out.append({"column": name, "applied": True, "bands": len(w["bands"])})
    return out


def apply_planner_stats(table: dict, facts, rows: int | None) -> dict:
    """PostgreSQL: the server's own column statistics replace the guessed distinct count and NULL share.

    pg_stats is already in the read-only catalog tier (no data values are read): n_distinct, null_frac, correlation.
    The correlation is recorded for the reader; the generator does not order rows by it yet."""
    stats = facts.planner_stats(table["name"]) if facts else {}
    total = rows or table.get("rows") or 0
    for c in table["columns"]:
        s = stats.get(c["name"])
        if not s:
            continue
        n = s.get("n_distinct")
        if c.get("kind") == "key" and n:
            real = int(round(n if n > 0 else -n * total))
            if real > 0:
                c.update(distinct_estimate=c.get("distinct"), distinct=real, evidence=REAL_CATALOG, confidence="high")
        if s.get("null_frac") is not None and (s["null_frac"] > 0 or c.get("null_fraction")):
            c.update(null_fraction=round(float(s["null_frac"]), 4), evidence=REAL_CATALOG)
        if s.get("correlation") is not None:
            c["correlation"] = s["correlation"]
    return table


def apply_facts(table: dict, engine: str, facts, db_sizes: bool = True, expect: dict | None = None) -> dict:
    """Replace what was guessed with what the real database says, and record which is which.

    Row counts come from the catalog. With a tier D sample, a key column's distinct count comes from the
    sample when the sample covered the whole table; otherwise the sampled count is kept beside the guess.
    Column sizes come from the catalog where it reports them (`apply_sizes`)."""
    table["rows_evidence"] = "inferred"
    for c in table["columns"]:
        c.setdefault("evidence", "inferred")
    apply_sizes(table, engine, facts if db_sizes else None)
    if not facts:
        return apply_expect(table, expect)
    rows = facts.rows(engine, table["name"])
    if rows:
        table.update(rows=rows, rows_basis="real catalog: the table's row count", rows_confidence="high", rows_evidence="real catalog")
    else:
        apply_expect(table, expect)
    if engine == "postgres":
        apply_planner_stats(table, facts, rows)
    sample = facts.sampled(engine, table["name"])
    if sample:
        whole = sample.get("sampled_rows", 0) >= (rows or table["rows"]) * 0.95
        for c in table["columns"]:
            stat = (sample.get("columns") or {}).get(c["name"])
            if not stat:
                continue
            c["sampled_distinct"] = stat.get("distinct_in_sample")
            if whole and c.get("kind") == "key" and stat.get("distinct_in_sample"):
                c.update(distinct=stat["distinct_in_sample"], evidence="real sample", confidence="high")
    return table


def observed_plan(observed: dict, profile: dict | None, facts, engine: str, version: str) -> dict:
    """What `codecop profile --observed` would ask: {tables, rank, estimate}.

    `tables`: the tables the statements production ran (observed.json) read that profile.json does not describe (a
    table it describes keeps its description; one bench gave a catalog-only description is asked about). `rank`: the
    input build_prompt and propose take: those tables' real definitions and the statements that read them.
    `estimate`: {cost_low_usd, cost_high_usd, basis}: the last profile run's cost per table when profile.json records
    one, else the rank stage's measured cost per query (rank.COST_PER_QUERY_USD), times what is asked."""
    from .rank import COST_PER_QUERY_USD
    have = {t["name"] for t in (profile or {}).get("tables") or [] if t.get("basis") != "catalog, no agent"}
    wanted = sorted({t for c in observed.get("candidates") or [] for t in c.get("tables") or []} - have)
    definitions = [d for d in (facts.definition(engine, n) for n in wanted) if d] if facts else []
    names = [d["name"] for d in definitions]
    cands = [{**{k: c.get(k) for k in ("finding", "id", "title", "site", "tables", "baseline_sql")}, "params": c.get("params") or {}, "variants": []}
             for c in observed.get("candidates") or [] if set(c.get("tables") or []) & set(names)]
    rank = {"engine": engine, "engine_version": version, "candidates": cands, "table_definitions": definitions}
    agent = (profile or {}).get("agent") or {}
    before = len((profile or {}).get("tables") or [])
    if agent.get("cost_usd") and before:
        per = float(agent["cost_usd"]) / before
        low, high = per * len(names), per * len(names) * 2
        basis = f"the last profile run: ${float(agent['cost_usd']):.2f} for {before} tables, {agent.get('cost_basis') or 'at API rates'}"
    else:
        low, high = COST_PER_QUERY_USD[0] * len(cands), COST_PER_QUERY_USD[1] * len(cands)
        basis = "the rank stage's measured cost per query"
    return {"tables": names, "rank": rank, "estimate": {"cost_low_usd": round(low, 2), "cost_high_usd": round(high, 2), "basis": basis}}


# What one table costs the profile step at API rates, low and high, when no earlier profile run says (a rough prior).
COST_PER_TABLE_USD = (0.05, 0.25)


def estimate(rank: dict, profile: dict | None = None) -> dict:
    """What `codecop profile` would spend, before it does: {tables, candidates, cost_low_usd, cost_high_usd, basis}.

    The last profile run's cost per table when profile.json records one, else COST_PER_TABLE_USD."""
    names = [d["name"] for d in rank.get("table_definitions") or []]
    agent = (profile or {}).get("agent") or {}
    before = len((profile or {}).get("tables") or [])
    if agent.get("cost_usd") and before:
        per = float(agent["cost_usd"]) / before
        low, high = per * len(names), per * len(names) * 2
        basis = f"the last profile run: ${float(agent['cost_usd']):.2f} for {before} tables, {agent.get('cost_basis') or 'at API rates'}"
    else:
        low, high = COST_PER_TABLE_USD[0] * len(names), COST_PER_TABLE_USD[1] * len(names)
        basis = "recorded profile runs' cost per table"
    return {"tables": names, "candidates": len(rank.get("candidates") or []), "cost_low_usd": round(low, 2),
            "cost_high_usd": round(high, 2), "basis": basis}


BIND = r"\{\s*(\w+)\s*:[^{}]+\}"
_QUAL = r'(?:"?(\w+)"?\.)?"?(\w+)"?'
# `t.col = {p:T}`, `col IN ({p:T})`, `col = ANY({p:T})`, and `{p:T} = t.col`
PARAM_EQ = re.compile(_QUAL + r"\s*(?:=|\bIN\b)\s*(?:ANY\s*)?\(?\s*" + BIND, re.I)
PARAM_EQ_REV = re.compile(BIND + r"\s*=\s*" + _QUAL, re.I)
FROM_ALIAS = re.compile(r'\b(?:FROM|JOIN)\s+((?:"?\w+"?\.)?"?\w+"?)(?:\s+(?:AS\s+)?(?!ON\b|WHERE\b|USING\b|JOIN\b|LEFT\b|INNER\b|CROSS\b|GROUP\b|ORDER\b|LIMIT\b)(\w+))?', re.I)
UUID_TEXT = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
RULE_FIXTURE_SHARE = 0.01           # a rule fixture's share of its table when no other fixture of the table says better
RULE_FIXTURE_MIN_ROWS = 100


def _first_value(value) -> str | None:
    """The first value of a parameter: an array literal `{a,b}` gives `a`; a list its first item."""
    if isinstance(value, list):
        value = value[0] if value else None
    if value is None:
        return None
    text = str(value).strip()
    if text.startswith("{") and text.endswith("}"):
        items = [x.strip().strip('"') for x in text[1:-1].split(",") if x.strip()]
        return items[0] if items else None
    return text


def _short(name: str) -> str:
    return name.replace('"', "").split(".")[-1].lower()


def rule_fixtures(prof: dict, rank_data: dict) -> list[dict]:
    """Fixtures for candidates the agent's profile never saw: a table described before (on the same definition) is not
    asked again, so a candidate added later (a second rank, `rank --focus assembled`) had no rows holding its parameter
    values, and its baseline read nothing ("parameters match no rows"). For each such candidate and table: the columns
    its filters compare with a parameter (`col = {p:T}`, `col IN`, `= ANY`), each given the candidate's own value, on a
    share of the rows like the table's other fixtures. Time columns get no value (their range is the window's), nor a
    column whose kind the value does not fit (a uuid column, a number). Changes `prof` in place; returns what was added
    ({table, finding, columns})."""
    from .rank import _columns
    tables = {t["name"]: t for t in prof.get("tables") or []}
    by_short: dict[str, list[dict]] = {}
    for t in tables.values():
        by_short.setdefault(_short(t["name"]), []).append(t)
    # the columns and types each table really has: its definition (the profile describes only some columns)
    fts = {}
    typed: dict[str, dict[str, str]] = {}
    for d in rank_data.get("table_definitions") or []:
        if rank_data.get("engine") == "sqlite":
            from .definitions import fts5_columns
            if columns := fts5_columns(d):
                fts[d["name"]] = columns
        got = _columns(d.get("create_sql") or "", d["name"])
        if got:
            # _columns returns the full declaration. Neither the name nor ON UPDATE CASCADE
            # makes a text column a date, and a referenced table can contain "int" in its name.
            typed[d["name"]] = {}
            for name, declaration in got[1].items():
                rest = re.sub(r'^\s*(?:"[^"]+"|[^\s]+)\s*', "", str(declaration or ""), count=1)
                typ = re.split(r"\b(?:not|null|references|constraint|default|primary|unique|check|collate|generated)\b",
                               rest.lower(), maxsplit=1)[0]
                typed[d["name"]][name.replace('"', "").lower()] = typ
    added = []
    for c in rank_data.get("candidates") or []:
        fid, sql, params = c.get("finding") or "", c.get("baseline_sql") or "", c.get("params") or {}
        if not fid or not sql or not params:
            continue
        # by its name; a bare name may meet the one table of that name in another schema, a qualified one never does
        mine = [tables.get(n) or ((by_short.get(_short(n)) or [None])[0] if "." not in n and len(by_short.get(_short(n)) or []) == 1 else None)
                for n in c.get("tables") or []]
        mine = [t for t in mine if t]
        if not mine:
            continue
        aliases = {}
        for m in FROM_ALIAS.finditer(sql):
            aliases[(m.group(2) or _short(m.group(1))).lower()] = _short(m.group(1))
        pairs = [(m.group(1), m.group(2), m.group(3)) for m in PARAM_EQ.finditer(sql)]
        pairs += [(m.group(2), m.group(3), m.group(1)) for m in PARAM_EQ_REV.finditer(sql)]
        want: dict[str, dict[str, str]] = {}
        single_row = set()
        for qual, col, pname in pairs:
            value = _first_value(params.get(pname))
            if value is None:
                continue
            col_l = col.lower()

            def has(t: dict) -> bool:
                return col_l in typed.get(t["name"], {}) or any(x["name"].lower() == col_l for x in t.get("columns") or [])
            owners = [t for t in mine if has(t)]
            if qual:
                owners = [t for t in owners if _short(t["name"]) == aliases.get(qual.lower(), qual.lower())]
            if not owners or (qual and len(owners) != 1):
                continue            # a column no table of the statement has, or a qualifier that names none: no guess
            # an unqualified column several tables have (each CTE filters its own table by the tenant): all of them, since
            # a fixture's rows are the same row numbers in every table (datagen.place_fixtures)
            for t in owners:
                spec = next((x for x in t.get("columns") or [] if x["name"].lower() == col_l), {})
                kind, sqltype = spec.get("kind") or "", typed.get(t["name"], {}).get(col_l, "")
                if kind == "unique":
                    # A reconstructed lookup by a natural key must meet one row, not a repeated
                    # slice of identical primary keys that SQLite would silently discard.
                    if not (c.get("reconstruction") and rank_data.get("engine") == "sqlite"
                            and t.get("basis") == "schema only, no agent" and re.search(r"\b(text|varchar|char|clob)\b", sqltype)):
                        continue
                    single_row.add(t["name"])
                if kind in ("timestamp", "constant", "expr") or re.search(r"time|date", sqltype) or \
                        ("uuid" in sqltype and not UUID_TEXT.match(value)) or \
                        ((kind in ("int", "float") or re.search(r"int|numeric|float|double|real|serial", sqltype))
                         and not re.fullmatch(r"-?\d+(\.\d+)?", value)):
                    continue        # a time gets its range; a constant or an expression keeps its own values
                want.setdefault(t["name"], {}).setdefault(spec.get("name") or col, value)
        # FTS5 table MATCH searches every indexed column. Put a simple search term on the
        # same fixture row as any equality filters. Leave structured search expressions alone.
        for t in mine:
            indexed = fts.get(t["name"])
            if not indexed:
                continue
            for m in re.finditer(r'(?i)\b(\w+)["`\]]?\s+MATCH\s+\{(\w+):[^{}]+\}', sql):
                term = str(params.get(m[2]) or "")
                if not re.fullmatch(r"\w{1,80}", term):
                    continue
                col = next((k for k, active in indexed.items() if active and m[1].lower() in (_short(t["name"]), k.lower())), "")
                if col:
                    want.setdefault(t["name"], {}).setdefault(col, term)
        for name, values in want.items():
            t = tables[name]
            have = t.setdefault("fixtures", [])
            if any(fid in str(f.get("id") or "").split("+") for f in have):
                continue            # the agent placed this candidate's rows itself
            # A compound lookup needs every value on the same row. Individually pinned values and
            # two different fixtures cannot establish that the combination exists.
            wanted = {(k.lower(), str(v)) for k, v in values.items()}
            if any(wanted <= {(v.get("column", "").lower(), str(v.get("value"))) for v in f.get("values") or []}
                   for f in have):
                continue
            if len(wanted) == 1 and wanted <= {(col["name"].lower(), str(p.get("value"))) for col in t.get("columns") or []
                                               for p in col.get("pinned") or []}:
                continue
            shares = sorted(float(f.get("share") or 0) for f in have if f.get("share"))
            share = shares[len(shares) // 2] if shares else RULE_FIXTURE_SHARE
            have.append({"id": fid, "share": 0 if name in single_row else share, "min_rows": 1 if name in single_row else RULE_FIXTURE_MIN_ROWS,
                         "values": [{"column": k, "value": v} for k, v in values.items()],
                         "basis": "rule: the candidate's own parameter values (the table was described before it)"})
            added.append({"table": name, "finding": fid, "columns": sorted(values)})
    return added


def merge_observed(profile: dict | None, got: dict, tables: list[str]) -> dict:
    """profile.json with the tables the agent described for the statements production ran added (`profiled_for`:
    observed). A table profile.json already describes is never replaced; the run's cost is kept beside the first one's."""
    import copy
    out = copy.deepcopy(profile) if profile else {k: got.get(k) for k in ("schema_version", "tool_version", "generated_at", "engine",
                                                                          "engine_version", "confirmed")} | {"tables": []}
    have = {t["name"] for t in out.get("tables") or [] if t.get("basis") != "catalog, no agent"}
    out["tables"] = [t for t in out.get("tables") or [] if t["name"] in have or t["name"] not in tables]
    for t in got.get("tables") or []:
        if t["name"] in tables and t["name"] not in have:
            out["tables"].append({**t, "profiled_for": "observed"})
    out.setdefault("observed_agent", []).append(got.get("agent") or {})
    if not out.get("agent"):
        out["agent"] = got.get("agent") or {}
    return out


def propose(rank: dict, root: Path, runner: AgentRunner, *, model: str | None = None,
            max_budget_usd: float | None = None, facts=None, db_sizes: bool = True, expect: dict | None = None, notes=None) -> dict:
    """`db_sizes=False`: the agent is not shown the real catalog's sizes and they are not applied (to test its estimates).
    `expect`, `notes`: the learnings (a person's expected rows, the notes block); see build_prompt."""
    result = runner.run(build_prompt(rank, facts, db_sizes, expect, notes), load_schema("profile_output"), root, model=model,
                        max_budget_usd=max_budget_usd)
    known = {t["name"] for t in rank["table_definitions"]}
    tables = []
    for t in result.output.get("tables", []):
        if t["name"] not in known:
            continue
        tables.append(apply_facts({
            "name": t["name"],
            "rows": int(t["rows"]),
            "rows_basis": t.get("rows_basis", ""),
            "rows_confidence": t.get("rows_confidence", "low"),
            "columns": [clean_column(c) for c in t.get("columns", [])],
            "fixtures": t.get("fixtures") or [],
            # relations.py: which columns hold another table's key, and which columns a row shares with that parent
            "relations": [{"column": r["column"], "parent_table": r["parent_table"], "parent_column": r["parent_column"],
                           "same_as_parent": [{"column": s["column"], "parent_column": s["parent_column"]}
                                              for s in r.get("same_as_parent") or [] if s.get("column") and s.get("parent_column")],
                           **({"absent_value": r["absent_value"]} if rank["engine"] == "sqlite" and r.get("absent_value") is not None else {}),
                           "basis": r.get("basis") or ""}
                          for r in t.get("relations") or [] if r.get("column") and r.get("parent_table") in known and r.get("parent_column")],
            **({"duplicate_share": float(t["duplicate_share"]), "duplicate_basis": t.get("duplicate_basis") or ""}
               if t.get("duplicate_share") is not None else {}),
        }, rank["engine"], facts, db_sizes, expect))
    return {
        "schema_version": 1,
        "tool_version": __version__,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "engine": rank["engine"],
        "engine_version": rank["engine_version"],
        "confirmed": False,
        "agent": {"runner": runner.name, "model": result.model, "cost_usd": result.cost_usd, **billing(runner),
                  "duration_s": result.duration_s, "turns": result.turns, "usage": result.usage},
        "tables": tables,
    }
