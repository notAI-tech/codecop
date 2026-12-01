"""What every plan shares: steps, real sizes, estimates, and the plan for setup statements nobody has a recipe for."""

from __future__ import annotations

import re

APPLY_DIR = "apply"
PLAN_FILE = "plan.json"
CHECK_FILE = "check.json"
# Which variant kinds are delivered as a change to the database. `rewrite` is a change to the code only.
MIGRATION_KINDS = ("ordering_key", "projection", "skip_index", "index", "materialized_view", "column_type", "partitioning")


def short(name: str) -> str:
    return name.replace("`", "").replace('"', "").split(".")[-1]


def step(id: str, title: str, phase: str, sql: list[str], *, effect: str = "change", reversible: bool = True, undo: list[str] | None = None,
         locks: str = "", expect: dict | None = None, estimate: dict | None = None, per_partition: dict | None = None,
         alternative_sql: list[str] | None = None, chips: list[str] | None = None, sandbox_settings: dict | None = None) -> dict:
    """One step of a plan.

    effect: `read` (changes nothing), `change`, or `destructive` (data is dropped).
    reversible: whether `undo_sql` takes the database back to where it was before this step.
    expect: for a read, what its rows must look like for the step to pass (see check.evaluate).
    per_partition: {"template": "... '{partition_id}' ...", "list_sql": ..., "partitions": [...]}: one statement per partition."""
    return {"id": id, "title": title, "phase": phase, "effect": effect, "reversible": bool(reversible), "undo_sql": list(undo or []),
            "locks": locks, "sql": [s.strip().rstrip(";") for s in sql], "expect": expect, "estimate": estimate, "per_partition": per_partition,
            "alternative_sql": list(alternative_sql or []), "chips": list(chips or []), "sandbox_settings": sandbox_settings or {}}


def number(steps: list[dict]) -> list[dict]:
    for i, s in enumerate(steps, start=1):
        s["n"] = i
        s["file"] = f"{i:02d}_{s['id']}.sql"
    return steps


def sql_file(plan: dict, s: dict, total: int) -> str:
    """The text of one step's .sql file: a short header, then the statements."""
    head = [f"-- codecop apply · {plan['finding']} · step {s['n']} of {total} · {s['title']}",
            f"-- phase: {s['phase']} · {'reads only' if s['effect'] == 'read' else ('reversible' if s['reversible'] else 'NOT reversible')}"
            + (f" · locks: {s['locks']}" if s["locks"] else "")]
    if s["undo_sql"]:
        head.append("-- undo: " + "; ".join(s["undo_sql"]))
    if s.get("estimate") and s["estimate"].get("label"):
        head.append(f"-- estimate: {s['estimate']['label']}")
    head += [f"-- {c}" for c in s["chips"]]
    body = [x + ";" for x in s["sql"]]
    pp = s.get("per_partition")
    if pp:
        if pp.get("partitions"):
            body += [pp["template"].replace("{partition_id}", p["id"]) + ";" + (f"   -- ~{human_bytes(p['bytes'])} (estimate)" if p.get("bytes") else "")
                     for p in pp["partitions"]]
        else:
            only = pp.get("scope") == "newest"
            body += ["-- For the newest partition only. List the partitions:" if only else "-- One statement per partition. List the partitions:",
                     "--   " + pp["list_sql"] + ";", "-- then run, for the last partition_id:" if only else "-- then run, for each partition_id:",
                     pp["template"] + ";"]
    if s["alternative_sql"]:
        body += ["", "-- Alternative:"] + ["-- " + x + ";" for x in s["alternative_sql"]]
    return "\n".join(head + [""] + body) + "\n"


def human_bytes(n) -> str:
    n = float(n or 0)
    for unit, size in (("TB", 1e12), ("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if abs(n) >= size:
            return f"{n / size:.1f} {unit}"
    return f"{n:.0f} B"


def human_duration(seconds: float) -> str:
    seconds = float(seconds or 0)
    for unit, size in (("d", 86400), ("h", 3600), ("min", 60)):
        if seconds >= size:
            return f"{seconds / size:.0f} {unit}" if seconds / size >= 10 else f"{seconds / size:.1f} {unit}"
    return f"{max(seconds, 1):.0f} s"


# ---- sizes ---------------------------------------------------------------

def real_table(catalog: dict | None, engine: str, table: str) -> dict | None:
    """The table as `codecop db pull` saw it. Never returns a database name: plans are files a developer passes around."""
    if not catalog:
        return None
    schema, _, name = table.replace('"', "").replace("`", "").rpartition(".")
    found = []
    for conn in (catalog.get("connections") or {}).values():
        if conn.get("engine") != engine:
            continue
        for t in conn.get("tables") or []:
            if t.get("name") != name:
                continue
            if engine == "postgres" and (t.get("schema") or "public") != (schema or "public"):
                continue
            found.append(t)
    if not found:
        return None
    t = max(found, key=lambda t: t.get("bytes_on_disk") or 0)
    return {"source": "real catalog", "rows": int(t.get("rows") or 0), "bytes_on_disk": int(t.get("bytes_on_disk") or 0),
            "uncompressed_bytes": int(t.get("uncompressed_bytes") or 0), "partitions": int(t.get("partitions") or 0),
            "min_partition": t.get("min_partition") or "", "max_partition": t.get("max_partition") or "",
            "partition_key": t.get("partition_key") or "", "parts": int(t.get("parts") or 0), "engine": t.get("engine") or "",
            "index_bytes": int(t.get("index_bytes") or 0), "kind": t.get("kind") or "",
            "dependent_views": sorted({short(f) for f in t.get("feeds") or []}), "same_name_tables": len(found)}


def table_sizes(findings: dict, catalog: dict | None, table: str) -> dict:
    """The best size we have for a table, and where it came from: the real catalog, the profile's estimate, or the sandbox."""
    real = real_table(catalog, findings["engine"], table)
    if real:
        return real
    definition = next((d for d in findings.get("table_definitions") or [] if d["name"] == table), {})
    if definition.get("source") == "real catalog" and definition.get("rows"):
        return {"source": "real catalog", "rows": int(definition["rows"]), "bytes_on_disk": int(definition.get("bytes_on_disk") or 0),
                "uncompressed_bytes": 0, "partitions": 0, "dependent_views": []}
    prof = next((t for t in findings.get("profile") or [] if t["name"] == table), None)
    if prof and prof.get("rows"):
        return {"source": "profile estimate", "rows": int(prof["rows"]), "bytes_on_disk": 0, "uncompressed_bytes": 0, "partitions": 0, "dependent_views": []}
    sb = sandbox_table(findings, table) or {}
    return {"source": "sandbox", "rows": int(sb.get("rows") or 0), "bytes_on_disk": int(sb.get("bytes_on_disk") or 0),
            "uncompressed_bytes": int(sb.get("uncompressed") or 0), "partitions": 0, "dependent_views": []}


def sandbox_table(findings: dict, table: str) -> dict | None:
    return next((t for t in findings.get("sandbox_tables") or [] if t["name"] == table and t.get("ok", True)), None)


def bench_setup_seconds(bench: dict | None, rank: dict | None, finding: dict, variant: dict) -> float | None:
    """How long the variant's setup took on the sandbox at the largest scale, when bench.json and rank.json are there to say."""
    if not bench or not rank or not bench.get("scales"):
        return None
    cand = next((c for c in rank.get("candidates") or [] if c.get("finding") == finding["finding"]), None)
    measured = next((f for f in bench["scales"][-1]["findings"] if f["finding"] == finding["finding"]), None)
    if not cand or not measured:
        return None
    for i, v in enumerate(cand["variants"]):
        if v["kind"] == variant["kind"] and v.get("sql") == variant.get("sql") and (v.get("setup_sql") or []) == (variant.get("setup_sql") or []):
            rec = next((r for r in measured["variants"] if r.get("index") == i), None)
            return float(rec["setup_s"]) if rec and rec.get("setup_s") else None
    return None


def estimates(findings: dict, finding: dict, variant: dict, table: str, sizes: dict, setup_s: float | None, *, slower: float = 1.0) -> dict:
    """Extra disk and duration for building the variant on the real table. Always an estimate: scaled from the sandbox.

    `slower`: how much slower the safe production form is than what the sandbox ran (CREATE INDEX CONCURRENTLY against a plain build)."""
    sb = sandbox_table(findings, table) or {}
    delta = int(variant.get("storage_delta_bytes") or 0)
    out: dict = {"is_estimate": True, "sizes_from": sizes["source"], "extra_disk_bytes": None, "duration_s": None, "basis": []}
    sb_bytes, sb_rows = int(sb.get("bytes_on_disk") or 0), int(sb.get("rows") or 0)
    if delta > 0 and sizes.get("bytes_on_disk") and sb_bytes:
        out["extra_disk_bytes"] = int(sizes["bytes_on_disk"] * delta / sb_bytes)
        out["basis"].append(f"disk: +{delta / sb_bytes:.0%} of the table in the sandbox, applied to {human_bytes(sizes['bytes_on_disk'])}")
    elif delta > 0 and sizes.get("rows") and sb_rows:
        out["extra_disk_bytes"] = int(delta * sizes["rows"] / sb_rows)
        out["basis"].append(f"disk: {human_bytes(delta)} for {sb_rows:,} sandbox rows, scaled to {sizes['rows']:,} rows")
    seconds = None
    if setup_s and setup_s >= 0.5:
        if sizes.get("uncompressed_bytes") and sb.get("uncompressed"):
            seconds = sizes["uncompressed_bytes"] / (sb["uncompressed"] / setup_s)
            out["basis"].append(f"time: the sandbox built it from {human_bytes(sb['uncompressed'])} uncompressed in {setup_s:g} s on a laptop, "
                                f"scaled to {human_bytes(sizes['uncompressed_bytes'])}")
        elif sizes.get("rows") and sb_rows:
            seconds = sizes["rows"] / (sb_rows / setup_s)
            out["basis"].append(f"time: the sandbox built it for {sb_rows:,} rows in {setup_s:g} s on a laptop, scaled to {sizes['rows']:,} rows")
    if seconds is not None:
        seconds *= slower
        out["duration_s"] = {"low": round(seconds * 0.5), "high": round(seconds * 2)}
    return out


def estimate_label(est: dict) -> str:
    bits = []
    if est.get("duration_s"):
        bits.append(f"{human_duration(est['duration_s']['low'])} to {human_duration(est['duration_s']['high'])}")
    if est.get("extra_disk_bytes"):
        bits.append(f"+{human_bytes(est['extra_disk_bytes'])} disk")
    return ", ".join(bits)


# ---- statements ----------------------------------------------------------

def normalize_sql(sql: str) -> str:
    return " ".join((sql or "").split()).rstrip(";").strip()


def render_clickhouse_params(sql: str, params: dict) -> str:
    """`{name:Type}` placeholders as literals, for a statement a person pastes into a client."""
    def one(m: re.Match) -> str:
        name, typ = m.group(1), m.group(2)
        if name not in params:
            return m.group(0)
        value = params[name]
        if isinstance(value, (list, tuple)):
            return "[" + ", ".join(repr(v) if isinstance(v, str) else str(v) for v in value) + "]"
        if re.match(r"(?:Nullable\()?(?:U?Int|Float|Decimal|Bool)", typ or "") and re.fullmatch(r"-?\d+(?:\.\d+)?", str(value)):
            return str(value)
        return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"
    return re.sub(r"\{(\w+):([^{}]+)\}", one, sql)


CH_CREATED = re.compile(r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(MATERIALIZED\s+VIEW|VIEW|TABLE|DICTIONARY)\s+(?:IF\s+NOT\s+EXISTS\s+)?([`\"\w.]+)", re.I)
PG_CREATED = re.compile(r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(UNIQUE\s+INDEX|INDEX|MATERIALIZED\s+VIEW|VIEW|TABLE|STATISTICS|TYPE|EXTENSION)\s+"
                        r"(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?([\"\w.-]+)", re.I)


def generic_plan(engine: str, finding: dict, variant: dict) -> tuple[list[dict], list[dict]]:
    """Setup statements this tool has no recipe for (a materialized view, a column type, partitioning): each one a step, as written.

    Returns (steps, warnings). Nothing is chunked or made online here; the plan says so."""
    statements = []
    for script in variant.get("setup_sql") or []:
        if engine == "postgres":
            from ..engines.pg_ddl import split_statements
            statements += split_statements(script)
        else:
            statements.append(script)
    steps, undo_all = [], []
    for i, stmt in enumerate(statements, start=1):
        stmt = stmt.strip().rstrip(";")
        created = (PG_CREATED if engine == "postgres" else CH_CREATED).match(stmt)
        head = " ".join(stmt.split()[:3]).upper()
        if created:
            kind = " ".join(created.group(1).upper().split()).replace("UNIQUE INDEX", "INDEX")
            undo = [f"DROP {kind} IF EXISTS {created.group(2)}"]
            steps.append(step(f"setup_{i}", f"{head.title()} {short(created.group(2))}"[:60], "build", [stmt], undo=undo))
            undo_all = undo + undo_all
        elif re.match(r"\s*INSERT\s+INTO", stmt, re.I):
            target = re.match(r"\s*INSERT\s+INTO\s+([`\"\w.]+)", stmt, re.I).group(1)
            steps.append(step(f"setup_{i}", f"Backfill {short(target)}", "backfill", [stmt], undo=[f"TRUNCATE TABLE {target}"],
                              chips=["one unbounded statement: split it by partition or key range before running it on a large table"]))
        else:
            steps.append(step(f"setup_{i}", head.title()[:60], "build", [stmt], reversible=False, chips=["no automatic undo: review"]))
    warnings = [{"code": "manual", "detail": f"{variant['kind'].replace('_', ' ')}: the statements are the ones the sandbox ran, in order; "
                                             "they are not rewritten into an online form"}]
    return steps, warnings
