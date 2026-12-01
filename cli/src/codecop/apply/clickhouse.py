"""ClickHouse plans: a new sorting key (copy, backfill by partition, swap), and a projection or skip index (add, materialize).

A sorting key cannot be changed in place, so a re-key is a second table:

    create it -> forward new inserts to it (a materialized view) -> backfill old data partition by partition
    -> compare the two tables per partition -> EXCHANGE TABLES -> keep the old copy until nobody wants it back

Views follow table names across EXCHANGE TABLES, so after the swap the forwarding view copies inserts the other
way and the old-key copy stays current: rolling back is the same EXCHANGE again. `codecop apply --check` proves that
on the sandbox for the server version in use rather than taking it on trust.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

from ..access import key_parts
from .common import estimate_label, estimates, human_bytes, normalize_sql, render_clickhouse_params, short, step

DEDUP_ENGINE = re.compile(r"(Replacing|Collapsing|Summing|Aggregating|Graphite)\w*MergeTree", re.I)
CLAUSE_END = re.compile(r"\b(?:PRIMARY\s+KEY|PARTITION\s+BY|SAMPLE\s+BY|ORDER\s+BY|TTL|SETTINGS|COMMENT)\b", re.I)
ADDED = re.compile(r"^\s*ALTER\s+TABLE\s+([`\"\w.]+)\s+ADD\s+(PROJECTION|INDEX)\s+(?:IF\s+NOT\s+EXISTS\s+)?([`\"\w]+)", re.I)
MATERIALIZE = re.compile(r"^\s*ALTER\s+TABLE\s+([`\"\w.]+)\s+MATERIALIZE\s+(PROJECTION|INDEX)\s+([`\"\w]+)", re.I)
WORD = re.compile(r"[A-Za-z_]\w*")


class PlanError(ValueError):
    """The plan cannot be written for this variant; the message says what is missing."""


def mask_nested(sql: str) -> str:
    """The statement with everything inside parentheses and quotes blanked out, same length: what is left is top level."""
    out, depth, quote = [], 0, ""
    i = 0
    while i < len(sql):
        c = sql[i]
        if quote:
            out.append(" ")
            if c == "\\" and quote == "'" and i + 1 < len(sql):
                out.append(" ")
                i += 1
            elif c == quote:
                quote = ""
        elif c in "'`\"":
            quote = c
            out.append(" ")
        elif c == "(":
            out.append("(" if depth == 0 else " ")
            depth += 1
        elif c == ")":
            depth -= 1
            out.append(")" if depth == 0 else " ")
        else:
            out.append(c if depth == 0 else " ")
        i += 1
    return "".join(out)


def clause(sql: str, keyword: str) -> tuple[int, int] | None:
    """Span of a top-level table clause's expression after the ENGINE (`ORDER BY`, `PARTITION BY`, `PRIMARY KEY`)."""
    masked = mask_nested(sql)
    engine = re.search(r"\bENGINE\s*=", masked, re.I)
    if not engine:
        return None
    m = re.compile(rf"\b{keyword}\b\s*", re.I).search(masked, engine.end())
    if not m:
        return None
    end = CLAUSE_END.search(masked, m.end())
    stop = end.start() if end else len(sql)
    return m.end(), len(sql[:stop].rstrip())


def engine_clause(sql: str) -> str:
    masked = mask_nested(sql)
    m = re.search(r"\bENGINE\s*=\s*", masked, re.I)
    if not m:
        return ""
    end = CLAUSE_END.search(masked, m.end())
    return sql[m.end():end.start() if end else len(sql)].strip()


def rekeyed_create(create_sql: str, table: str, new_table: str, new_key: list[str]) -> tuple[str, list[dict]]:
    """The table's own CREATE statement with another name and another ORDER BY. Everything else is kept as it is."""
    sql = create_sql.strip().rstrip(";")
    head = re.match(r"\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([`\"\w.]+)", sql, re.I)
    order = clause(sql, r"ORDER\s+BY")
    if not head or not order:
        raise PlanError(f"the definition of {table} has no CREATE TABLE ... ENGINE ... ORDER BY to rewrite")
    warnings = []
    key_sql = "(" + ", ".join(new_key) + ")"
    sql = sql[:order[0]] + key_sql + sql[order[1]:]
    primary = clause(sql, r"PRIMARY\s+KEY")
    if primary:
        old_primary = key_parts(sql[primary[0]:primary[1]])
        if old_primary != new_key[:len(old_primary)]:
            sql = sql[:primary[0]] + key_sql + sql[primary[1]:]
            warnings.append({"code": "primary_key", "detail": "PRIMARY KEY was set to the whole new key: it must be a prefix of ORDER BY"})
    sql = sql[:head.start(1)] + new_table + sql[head.end(1):]
    engine = engine_clause(sql)
    if re.match(r"(Replicated|Shared)", engine, re.I) and re.search(r"\(\s*'", engine) and not re.search(r"\{uuid\}|\{table\}", engine):
        warnings.append({"code": "replica_path", "detail": "the engine names a fixed replica path: give the new table its own"})
    return sql, warnings


def row_hash(create_sql: str) -> str:
    """A hash of a whole row that a NULL cannot blank out.

    `cityHash64(*)` is NULL for any row with a NULL in it, and sum() skips NULLs, so it would compare nothing for such rows.
    A tuple hashes with its NULLs. Semi-structured columns (JSON, Dynamic, Variant) cannot be hashed inside a tuple on
    every supported version, so a table that has one is hashed through its text form."""
    if re.search(r"\bJSON\b|\bObject\s*\(|\bDynamic\b|\bVariant\s*\(", create_sql):
        return "cityHash64(toString(tuple(*)))"
    return "cityHash64(tuple(*))"


def month_range(first: str, last: str) -> list[str]:
    y, m, out = int(first[:4]), int(first[4:]), []
    while (y, m) <= (int(last[:4]), int(last[4:])) and len(out) < 2000:
        out.append(f"{y:04d}{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def partitions(sizes: dict) -> list[dict]:
    """The real partitions, when the catalog pins them down: the key's shape, the first and last partition, and their count.

    The catalog holds totals per table, so each partition's size is the table's divided evenly: an estimate, marked so."""
    key, first, last, count = sizes.get("partition_key") or "", sizes.get("min_partition") or "", sizes.get("max_partition") or "", sizes.get("partitions") or 0
    ids: list[str] = []
    if re.match(r"toYYYYMM\(", key) and re.fullmatch(r"\d{6}", first) and re.fullmatch(r"\d{6}", last):
        ids = month_range(first, last)
    elif re.match(r"(toYYYYMMDD|toDate)\(", key) and re.fullmatch(r"\d{8}", first.replace("-", "")) and re.fullmatch(r"\d{8}", last.replace("-", "")):
        a, b = (date(int(x[:4]), int(x[4:6]), int(x[6:])) for x in (first.replace("-", ""), last.replace("-", "")))
        ids = [(a + timedelta(days=i)).strftime("%Y%m%d") for i in range(min((b - a).days + 1, 4000))]
    elif not key and count <= 1:
        ids = ["all"]
    if not ids or (count and len(ids) != count):
        return []         # gaps or a key we cannot enumerate: the plan lists them with a query instead of guessing
    n = len(ids)
    return [{"id": p, "bytes": (sizes.get("bytes_on_disk") or 0) // n or None, "rows": (sizes.get("rows") or 0) // n or None,
             "sizes_are": "the table's totals divided evenly (estimate)"} for p in ids]


def key_columns(parts: list[str], columns: set[str] | None = None) -> set[str]:
    return {w for p in parts for w in WORD.findall(p) if columns is None or w in columns}


def other_readers(inventory: dict | None, table: str, old_create: str, new_create: str, finding: dict) -> dict:
    """Every other call site that reads or writes the table, and whether its filters still line up with the key after the change."""
    from ..access import table_access

    readers, writers = [], []
    name = short(table)
    for s in (inventory or {}).get("call_sites") or []:
        if s.get("engine") != "clickhouse" or s.get("is_test") or name not in [short(t) for t in (s.get("tables") or []) + (s.get("writes") or [])]:
            continue
        where = {"file": s["file"], "line": s["line"], "symbol": s.get("symbol") or ""}
        if s.get("statement") in ("insert", "update", "delete") or name in [short(t) for t in s.get("writes") or []]:
            writers.append({**where, "statement": s.get("statement")})
            continue
        if s.get("statement") != "select" or (s["file"] == finding["site"]["file"] and s["line"] == finding["site"]["line"]):
            continue
        try:
            before = table_access(old_create, name, s.get("sql") or "")
            after = table_access(new_create, name, s.get("sql") or "")
            b, a = (sum(1 for f in x["filters"] if f["key"] == "used") for x in (before, after))
            effect = "unknown" if not before["filters"] else "better" if a > b else "worse" if a < b else "same"
        except Exception:
            effect = "unknown"
        readers.append({**where, "effect": effect})
    order = {"worse": 0, "unknown": 1, "better": 2, "same": 3}
    readers.sort(key=lambda r: (order[r["effect"]], r["file"], r["line"]))
    return {"readers": readers, "writers": writers, "counts": {k: sum(1 for r in readers if r["effect"] == k) for k in order}}


def confirm_step(finding: dict, sql: str, expect_text: str, expected: dict | None) -> dict:
    """The benchmarked query under EXPLAIN on the real table, for a person to look at; `--check` measures it on the sandbox."""
    shown = render_clickhouse_params(normalize_sql(sql), finding.get("params") or {})
    return step("confirm", "Confirm the query reads less", "confirm", [f"EXPLAIN indexes = 1 {shown}"], effect="read",
                chips=["parameter values are the sandbox's: use real ones", expect_text],
                expect={"measure": {"sql": sql, "params": finding.get("params") or {}, **(expected or {})}})


def expected_read(variant: dict) -> dict | None:
    """What the benchmark measured for this variant at the largest scale: the number `--check` holds the migrated table to."""
    done = [s for s in variant.get("scales") or [] if s.get("variant") and s["variant"].get("ok")]
    if not done:
        return None
    s = done[-1]
    return {"table_rows": s["rows"], "baseline_read_rows": s["baseline"]["read_rows"], "baseline_read_bytes": s["baseline"]["read_bytes"],
            "read_rows": s["variant"]["read_rows"], "read_bytes": s["variant"]["read_bytes"]}


def rekey_plan(findings: dict, finding: dict, variant: dict, sizes: dict, setup_s: float | None, inventory: dict | None) -> dict:
    new_key = variant.get("new_order_by") or []
    table = next((t for t in finding["tables"] if any(short(t) + "__codecop_variant" in s for s in variant.get("setup_sql") or [])), None) or \
        (finding["tables"][0] if len(finding["tables"]) == 1 else None)
    definition = next((d for d in findings.get("table_definitions") or [] if d["name"] == table), None)
    if not new_key or not table or not definition:
        raise PlanError("the variant does not name one table and one new sorting key")
    create_sql = definition["create_sql"]
    new_table, feed = f"{table}__rekey", f"{table}__rekey_feed"
    new_create, warnings = rekeyed_create(create_sql, table, new_table, new_key)
    order = clause(create_sql.strip().rstrip(";"), r"ORDER\s+BY")
    old_key = key_parts(create_sql.strip().rstrip(";")[order[0]:order[1]]) if order else []
    engine = engine_clause(create_sql)
    dedup = bool(DEDUP_ENGINE.search(engine))
    final = " FINAL" if dedup else ""
    if dedup and key_columns(old_key) != key_columns(new_key):
        warnings.append({"code": "dedup_key_changes", "detail": f"{engine.split('(')[0]} collapses rows by the sorting key: a key with other columns "
                                                               "changes which rows are kept"})
    part_clause = clause(create_sql.strip().rstrip(";"), r"PARTITION\s+BY")
    partitioned = bool(part_clause)
    var_part = re.search(r"\bPARTITION\s+BY\s+(.+?)\s+ORDER\s+BY\b", " ".join(variant.get("setup_sql") or []), re.I | re.S)
    if var_part and partitioned and normalize_sql(var_part.group(1)) != normalize_sql(create_sql.strip().rstrip(";")[part_clause[0]:part_clause[1]]):
        warnings.append({"code": "partitioning_differs", "detail": "the benchmarked variant also changed PARTITION BY; this plan keeps the current one"})
    parts = partitions(sizes) if sizes["source"] == "real catalog" else []
    est = estimates(findings, finding, variant, table, sizes, setup_s)
    if est["extra_disk_bytes"] is None and sizes.get("bytes_on_disk"):
        est["extra_disk_bytes"] = sizes["bytes_on_disk"]
        est["basis"].append("disk: a full second copy of the table")
    est["label"] = estimate_label(est)
    list_sql = (f"SELECT partition_id, sum(rows) AS rows, sum(bytes_on_disk) AS bytes_on_disk FROM system.parts WHERE active AND database = currentDatabase() "
                f"AND table = '{short(table)}' GROUP BY partition_id ORDER BY partition_id")
    compare = ("SELECT partition_id, sumIf(rows, side = 'old') AS old_rows, sumIf(rows, side = 'new') AS new_rows, {ok} AS ok FROM ("
               f"SELECT 'old' AS side, _partition_id AS partition_id, count() AS rows{{sum}} FROM {table}{final} GROUP BY partition_id UNION ALL "
               f"SELECT 'new' AS side, _partition_id AS partition_id, count() AS rows{{sum}} FROM {new_table}{final} GROUP BY partition_id"
               ") GROUP BY partition_id ORDER BY partition_id")
    counts_sql = compare.format(ok="old_rows = new_rows", sum="")
    checksum_sql = compare.format(ok="old_rows = new_rows AND sumIf(checksum, side = 'old') = sumIf(checksum, side = 'new')",
                                  sum=f", sum({row_hash(create_sql)}) AS checksum")
    code = other_readers(inventory, table, create_sql, new_create, finding)
    views = sizes.get("dependent_views") or []
    newest = parts[-1]["id"] if parts else ""
    backfill_chips = [f"re-run one partition: ALTER TABLE {new_table} DROP PARTITION ID '<id>', then its INSERT again"]
    if dedup:
        backfill_chips.append("a row written while its partition is copied lands twice (feed view and backfill): the next step collapses those")
    else:
        backfill_chips.append("a row inserted while its partition is copied can land twice: pause writes for the newest partition, or dedupe it after")
        warnings.append({"code": "duplicates_possible", "detail": "the engine does not collapse duplicates: the newest partition needs a write pause "
                                                                 "while it is copied"})
    steps = [
        step("precheck", "Check the database and list the partitions", "prepare", [
            "SELECT engine FROM system.databases WHERE name = currentDatabase()",
            "SELECT sum(free_space) AS free_bytes FROM system.disks",
            list_sql,
        ], effect="read", expect={"statement": 0, "every_in": {"engine": ["Atomic", "Replicated", "Shared"]}},
            chips=["EXCHANGE TABLES needs an Atomic, Replicated or Shared database"]
            + ([f"needs about {human_bytes(est['extra_disk_bytes'])} free (estimate)"] if est.get("extra_disk_bytes") else [])),
        step("create_table", f"Create {short(new_table)} with the new key", "build", [new_create], undo=[f"DROP TABLE IF EXISTS {new_table}"],
             locks="none", chips=["same columns, engine, partitioning, indexes and settings; only ORDER BY differs"]),
        step("catch_up", "Forward new inserts to the new table", "catch_up",
             [f"CREATE MATERIALIZED VIEW {feed} TO {new_table} AS SELECT * FROM {table}"], undo=[f"DROP VIEW IF EXISTS {feed}"], locks="none",
             chips=["every INSERT into the table from now on also lands in the new one", "ALTER ... UPDATE/DELETE on the old table are not forwarded: hold them until the swap",
                    "instead of this view: write to both tables from the application"]),
        step("backfill", "Backfill, one partition at a time", "backfill", [], undo=[f"TRUNCATE TABLE {new_table}"], locks="none",
             estimate={k: est[k] for k in ("is_estimate", "duration_s", "extra_disk_bytes", "basis", "label", "sizes_from")},
             per_partition={"template": f"INSERT INTO {new_table} SELECT * FROM {table} WHERE _partition_id = '{{partition_id}}'",
                            "list_sql": list_sql, "partitions": parts, "newest": newest,
                            "source": "real catalog" if parts else "listed at run time"},
             chips=backfill_chips),
        *([step("settle", "Collapse rows copied twice in the newest partition", "backfill", [], locks="none: a merge",
                per_partition={"template": f"OPTIMIZE TABLE {new_table} PARTITION ID '{{partition_id}}' FINAL", "list_sql": list_sql,
                               "partitions": parts[-1:], "newest": newest, "scope": "newest", "source": "real catalog" if parts else "listed at run time"},
                chips=["only the partition that was still being written during the backfill", "a read without FINAL would otherwise see those rows twice until a merge",
                       "removes nothing a FINAL read returns"])] if dedup else []),
        step("verify_counts", "Compare row counts per partition", "verify", [counts_sql], effect="read", expect={"min_rows": 1, "every": {"ok": 1}},
             chips=["ok must be 1 in every row"] + (["FINAL: both tables are compared after collapsing row versions"] if dedup else [])),
        step("verify_checksums", "Compare a checksum per partition", "verify", [checksum_sql], effect="read", expect={"min_rows": 1, "every": {"ok": 1}},
             chips=["reads both tables in full", "ok must be 1 in every row", "a row that arrives mid-query can flip one partition: run it again"]),
        step("swap", "Swap the two tables", "swap", [f"EXCHANGE TABLES {table} AND {new_table}"], undo=[f"EXCHANGE TABLES {table} AND {new_table}"],
             locks="a metadata lock on both tables for the instant of the swap", alternative_sql=[f"RENAME TABLE {table} TO {table}__old_key, {new_table} TO {table}"],
             chips=["atomic: queries see the old table or the new one, never neither", f"afterwards {short(new_table)} holds the OLD key's data",
                    "the feed view now copies inserts into the old-key copy, so undoing loses nothing",
                    "alternative (Ordinary database, not atomic) is in the file"]
             + ([f"{len(views)} dependent view{'s keep' if len(views) != 1 else ' keeps'} reading the table by name"] if views else [])),
        confirm_step(finding, finding["baseline_sql"], "the key condition should now start with " + new_key[0], expected_read(variant)),
        step("cleanup", "Drop the old-key copy", "cleanup", [f"DROP VIEW IF EXISTS {feed}", f"DROP TABLE IF EXISTS {new_table}"], effect="destructive",
             reversible=False, locks="none",
             chips=["only after the new key has run in production long enough", "frees the second copy's disk", "after this, going back is a new migration"]),
    ]
    rollback = [
        {"when": "before the swap", "possible": True, "loses": "nothing", "sql": [f"DROP VIEW IF EXISTS {feed}", f"DROP TABLE IF EXISTS {new_table}"]},
        {"when": "after the swap, before cleanup", "possible": True, "loses": "nothing: the old-key copy was kept current",
         "sql": [f"EXCHANGE TABLES {table} AND {new_table}"]},
        {"when": "after cleanup", "possible": False, "loses": "the old-key copy is gone", "sql": []},
    ]
    same_query = normalize_sql(variant.get("sql", "").replace(f"{short(table)}__codecop_variant", short(table))) == normalize_sql(finding["baseline_sql"])
    return {
        "recipe": "rekey", "table": table, "new_table": new_table, "old_key": old_key, "new_key": new_key, "engine": engine.split("(")[0], "collapses_duplicates": dedup,
        "sizes": sizes, "estimates": est, "warnings": warnings, "steps": steps, "rollback": rollback,
        "dependent_views": views,
        "code": {"needs_patch": not same_query,
                 "call_sites": [{"file": finding["site"]["file"], "line": finding["site"]["line"], "symbol": finding["site"].get("symbol") or "",
                                 "change": "none: the table keeps its name" if same_query else "the query changes too: see the patch"}],
                 "other_readers": code["readers"][:40], "reader_counts": code["counts"], "writers": code["writers"][:20]},
    }


def alter_plan(findings: dict, finding: dict, variant: dict, catalog_sizes, setup_seconds: float | None) -> dict:
    """A projection or a data-skipping index: add it (metadata only), build it for existing parts, partition by partition."""
    setup = [s.strip().rstrip(";") for s in variant.get("setup_sql") or []]
    added = [(m.group(1), m.group(2).upper(), m.group(3)) for s in setup if (m := ADDED.match(s))]
    if not added:
        raise PlanError("the variant's setup has no ALTER TABLE ... ADD PROJECTION or ADD INDEX")
    word = {"PROJECTION": "projection", "INDEX": "skip index"}
    steps, warnings, rollback_sql, all_sizes, total = [], [], [], {}, {"extra_disk_bytes": 0, "low": 0, "high": 0}
    tables = list(dict.fromkeys(t for t, _, _ in added))
    for t in tables:
        all_sizes[t] = catalog_sizes(next((x for x in finding["tables"] if short(x) == short(t)), t))
    steps.append(step("precheck", "Check free disk and running mutations", "prepare", [
        "SELECT sum(free_space) AS free_bytes FROM system.disks",
        "SELECT table, count() AS unfinished FROM system.mutations WHERE database = currentDatabase() AND NOT is_done AND table IN ("
        + ", ".join(f"'{short(t)}'" for t in tables) + ") GROUP BY table",
    ], effect="read", expect={"statement": 1, "max_rows": 0}, chips=["no mutation should be running on the table"]))
    handled = set()
    for i, stmt in enumerate(setup):
        m = ADDED.match(stmt)
        if m:
            table, kind, name = m.group(1), m.group(2).upper(), m.group(3)
            sizes = all_sizes[table]
            est = estimates(findings, finding, {**variant, "storage_delta_bytes": int((variant.get("storage_delta_bytes") or 0) / len(added))},
                            next((x for x in finding["tables"] if short(x) == short(table)), table), sizes,
                            setup_seconds / len(added) if setup_seconds else None)
            est["label"] = estimate_label(est)
            for k, v in (("extra_disk_bytes", est["extra_disk_bytes"] or 0), ("low", (est["duration_s"] or {}).get("low", 0)),
                         ("high", (est["duration_s"] or {}).get("high", 0))):
                total[k] += v
            total.setdefault("basis", []).extend(b for b in est["basis"] if b not in total.get("basis", []))
            drop = f"ALTER TABLE {table} DROP {kind} IF EXISTS {name}"
            rollback_sql.insert(0, drop)
            parts = partitions(sizes) if sizes["source"] == "real catalog" else []
            list_sql = (f"SELECT partition_id, sum(rows) AS rows, sum(bytes_on_disk) AS bytes_on_disk FROM system.parts WHERE active AND "
                        f"database = currentDatabase() AND table = '{short(table)}' GROUP BY partition_id ORDER BY partition_id")
            add = re.sub(rf"\bADD\s+{kind}\s+(?!IF\s+NOT\s+EXISTS)", f"ADD {kind} IF NOT EXISTS ", stmt, count=1, flags=re.I)
            steps.append(step(f"add_{short(name)}", f"Add the {word[kind]} {short(name)} to {short(table)}", "build", [add], undo=[drop],
                              locks="a metadata change; reads and writes continue", chips=["new parts get it from now on; existing data is untouched"]))
            steps.append(step(f"materialize_{short(name)}", f"Build it for existing data, one partition at a time", "backfill", [], undo=[drop],
                              locks="none: a background mutation rewrites parts",
                              estimate={k: est[k] for k in ("is_estimate", "duration_s", "extra_disk_bytes", "basis", "label", "sizes_from")},
                              per_partition={"template": f"ALTER TABLE {table} MATERIALIZE {kind} {name} IN PARTITION ID '{{partition_id}}'",
                                             "list_sql": list_sql, "partitions": parts, "newest": parts[-1]["id"] if parts else "",
                                             "source": "real catalog" if parts else "listed at run time"},
                              chips=["runs in the background: each statement returns at once", "to stop one: KILL MUTATION WHERE mutation_id = '<id>'"],
                              sandbox_settings={"mutations_sync": 2}))
            exists = (f"SELECT count() AS parts, countIf(has(projections, '{short(name)}')) AS built FROM system.parts WHERE active AND "
                      f"database = currentDatabase() AND table = '{short(table)}'" if kind == "PROJECTION" else
                      f"SELECT count() AS indexes FROM system.data_skipping_indices WHERE database = currentDatabase() AND table = '{short(table)}' "
                      f"AND name = '{short(name)}'")
            steps.append(step(f"verify_{short(name)}", "Check the build finished", "verify", [
                f"SELECT count() AS unfinished, countIf(latest_fail_reason != '') AS failed FROM system.mutations WHERE database = currentDatabase() "
                f"AND table = '{short(table)}' AND NOT is_done", exists,
            ], effect="read", expect={"statement": 0, "every": {"unfinished": 0, "failed": 0}},
                chips=["unfinished must reach 0"] + (["built must equal parts"] if kind == "PROJECTION" else [])))
            handled.add(i)
        elif MATERIALIZE.match(stmt):
            handled.add(i)
    for i, stmt in enumerate(setup):
        if i not in handled:
            steps.insert(1, step(f"setup_{i + 1}", " ".join(stmt.split()[:4])[:60], "build", [stmt], reversible=False,
                                 chips=["as the sandbox ran it; no automatic undo"]))
            warnings.append({"code": "manual", "detail": "one setup statement is not an ADD or MATERIALIZE: it is run as written"})
    kind_words = sorted({word[k] for _, k, _ in added})
    steps.append(confirm_step(finding, variant["sql"], f"the plan should show the {' / '.join(kind_words)} narrowing the read", expected_read(variant)))
    est_all = {"is_estimate": True, "extra_disk_bytes": total["extra_disk_bytes"] or None,
               "duration_s": {"low": total["low"], "high": total["high"]} if total["high"] else None,
               "sizes_from": sorted({s["source"] for s in all_sizes.values()})[0], "basis": total.get("basis", [])}
    est_all["label"] = estimate_label(est_all)
    same_query = normalize_sql(variant.get("sql", "")) == normalize_sql(finding["baseline_sql"])
    return {
        "recipe": "projection" if added[0][1] == "PROJECTION" else "skip_index", "table": tables[0], "tables": tables,
        "sizes": all_sizes[tables[0]], "estimates": est_all, "warnings": warnings, "steps": steps,
        "rollback": [{"when": "at any point", "possible": True, "loses": "nothing: the table's data is not touched", "sql": rollback_sql}],
        "code": {"needs_patch": not same_query, "call_sites": [{
            "file": finding["site"]["file"], "line": finding["site"]["line"], "symbol": finding["site"].get("symbol") or "",
            "change": "none: the query is unchanged" if same_query else "the query changes too: see the patch"}],
            "other_readers": [], "reader_counts": {}, "writers": []},
    }
