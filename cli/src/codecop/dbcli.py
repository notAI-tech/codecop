"""`codecop db`: read a real database, read-only, to replace guesses with facts. See realdb/__init__.py for the rules."""

from __future__ import annotations

import json
from . import statedir
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from . import __version__, realdb
from .realdb import AUDIT_FILE, CATALOG_FILE, MATCH_FILE, SAMPLE_FILE, WORKLOAD_FILE, Audit, DbError, Refused

db_app = typer.Typer(add_completion=False, no_args_is_help=True,
                     help="Read a real database, read-only: catalog, workload, plans. Nothing is written to it, ever.")
console = Console()
err = Console(stderr=True)

ENV_HELP = "Env file with the connection variables (CH_*/CLICKHOUSE_*, PG_*/POSTGRES_*, DATABASE_URL). Read at run time; never copied."
TLS_NO_VERIFY_HELP = ("Connect over TLS without verifying the server's certificate (a self-signed one). Said on every run. Prefer "
                      "--tls-ca-file. Per connection: tls_no_verify = true under [db.<connection>] in codecop.toml.")
TLS_CA_HELP = ("Verify the server's certificate against this CA file (PEM), for a self-signed or private CA. Per connection: "
               "tls_ca_file under [db.<connection>] in codecop.toml.")
MAP_HELP = "Name the variables yourself: name.field=VARIABLE, e.g. analytics.engine=clickhouse analytics.host=MY_CH_HOST. Repeatable."


def _human(n: float | None) -> str:
    if n is None:
        return "-"
    for unit, size in (("T", 1e12), ("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(n) >= size:
            return f"{n / size:.1f}{unit}"
    return f"{n:.0f}"


def _bytes(n: float | None) -> str:
    if n is None:
        return "-"
    for unit, size in (("TB", 1e12), ("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if abs(n) >= size:
            return f"{n / size:.1f} {unit}"
    return f"{n:.0f} B"


def connections(root: Path, env_file: Optional[Path], maps: list[str], engine: Optional[str], only: list[str], *,
                tls_no_verify: bool = False, tls_ca_file: Optional[Path] = None) -> list[realdb.Connection]:
    """The connections to read, each with its TLS choice: --tls-ca-file / --tls-no-verify, then tls_ca_file /
    tls_no_verify under [db.<connection>] and then [db] in codecop.toml, then CODECOP_DB_TLS_NO_VERIFY=1 (realdb.apply_tls)."""
    try:
        config = realdb.load_toml_db(root)
        found = realdb.load_connections(env_file, maps=maps, config=config)
        realdb.apply_tls(found, config, root=root, no_verify=bool(tls_no_verify), ca_file=tls_ca_file)
    except DbError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(2)
    if engine:
        wanted = {"pg": "postgres", "postgresql": "postgres", "ch": "clickhouse"}.get(engine.lower(), engine.lower())
        found = [c for c in found if c.engine == wanted]
    if only:
        found = [c for c in found if c.name in only]
    if not found:
        err.print("[red]No database connection found.[/red] Expected CH_*/CLICKHOUSE_* or PG_*/POSTGRES_*/DATABASE_URL variables "
                  "in the env file, or name them with --map.")
        raise typer.Exit(2)
    for conn in found:
        warning = realdb.tls_warning(conn)
        if warning:
            err.print(f"[yellow]{warning}[/yellow]", highlight=False)
    return found


def every_database(conns: list[realdb.Connection], databases: list[str]) -> list[realdb.Connection]:
    """PostgreSQL: one connection per database named with --database (same server and sign-in, another database), each
    pulled and stored as its own connection `<name>:<database>`, so a repository whose statements read tables of several
    databases gets all of them (the sandbox and the matcher read every connection of the engine). The env file's own
    database is kept. ClickHouse describes several databases over one connection (--database is passed to its catalog)."""
    import dataclasses
    out: list[realdb.Connection] = []
    for c in conns:
        out.append(c)
        if c.engine != "postgres":
            continue
        for db in dict.fromkeys(databases):
            if db and db != c.database:
                out.append(dataclasses.replace(c, name=f"{c.name}:{db}", database=db, notes=list(c.notes)))
    return out


def tls_planned(conn: realdb.Connection) -> str:
    """The TLS mode a connection asks for, before connecting (a local server may still fall back, and says so)."""
    kind, why = realdb.tls_request(conn)
    return realdb.tls_mode_text(kind, conn, why)


def planned_statements(engine: str, tiers: set[str], settings: dict | None = None) -> list[realdb.Statement]:
    """What a command would send, for --dry-run, with the limits the settings give each. Tier C and D statements depend
    on what A and B return. A statement a setting switches off is not listed."""
    if engine == "clickhouse":
        from .realdb.clickhouse import STATEMENTS
    else:
        from .realdb.postgres import STATEMENTS
    s = settings or {}
    # the resource statements and the switch of each
    switches = {"ch.workload.memory": "memory", "ch.workload.resource_totals": "cpu", "ch.workload.resources": "cpu",
                "ch.workload.failures": "failures", "ch.workload.pressure": "pressure", "ch.check.capacity": "capacity",
                "pg.workload.resource_totals": "cpu", "pg.workload.resources": "cpu", "pg.workload.temp": "cpu",
                "pg.check.settings": "capacity", "pg.workload.kcache": "kcache"}

    def switched_off(statement_id: str) -> bool:
        key = next((k for k in sorted(switches, key=len, reverse=True) if statement_id.startswith(k)), None)
        return key is not None and not bool(s.get(switches[key], True))

    if engine != "clickhouse":
        return [st for st in STATEMENTS.values() if st.tier in tiers and not switched_off(st.id)]
    spread = s.get("spread", "auto")

    def sent(statement_id: str) -> bool:
        if switched_off(statement_id):
            return False
        if statement_id.startswith("ch.catalog.partition_"):
            return bool(s.get("partition_detail", True))
        if statement_id.startswith("ch.workload.selected"):
            return bool(s.get("selected", True))
        for key in ("tags", "comments", "clients", "columns", "repeats", "minutes", "inserts"):
            if statement_id.startswith(f"ch.workload.{key}"):
                return bool(s.get(key, True))
        if statement_id.startswith("ch.workload.spread"):
            approximate = statement_id.startswith("ch.workload.spread_tdigest")
            return spread == "auto" or (spread == "tdigest" and approximate) or (spread == "exact" and not approximate)
        return True
    return [realdb.with_limits(st, s.get("limits")) for st in STATEMENTS.values() if st.tier in tiers and sent(st.id)]


def minutes_size(settings: dict, hours: int) -> tuple[int, int]:
    """The most rows ch.workload.minutes can return for a window of `hours`, and about how many bytes they take in
    db_workload.json: every kept shape running every minute (a minute of a dense series is about four characters)."""
    rows = min(int(settings["minutes_shapes"]) * (max(int(hours), 1) * 60 + 1), int(settings["minutes_max_rows"]))
    return rows, rows * 4


def print_statements(conn: realdb.Connection, tiers: set[str], *, plans: bool, sample: bool, settings: dict | None = None,
                     hours: int = 24) -> None:
    console.print(f"\n[bold]{conn.label}[/bold]: would send these statements (not connecting)")
    console.print(f"  TLS: {tls_planned(conn)}", markup=False, highlight=False)
    for s in planned_statements(conn.engine, tiers, settings):
        lim = s.limits
        console.print(f"  [bold]{s.id}[/bold] (tier {s.tier}{', optional' if s.optional else ''}): {s.purpose}", markup=True, highlight=False)
        console.print(f"    limits: {lim.seconds}s, {lim.rows_to_read:,} rows to read, {_bytes(lim.bytes_to_read)} to read, "
                      f"{lim.result_rows:,} result rows, {_bytes(lim.memory_bytes)} memory, {lim.threads} threads", highlight=False)
        console.print("    " + " ".join(s.sql.split()), markup=False, highlight=False, soft_wrap=True)
    if conn.engine == "clickhouse":
        console.print("  Every request also carries readonly=1. The `.all_replicas` workload statements are used only when the "
                      "server has more than one replica.", highlight=False)
        p = settings or realdb.pull_settings(None)
        if "A" in tiers and p["partition_detail"]:
            console.print(f"  Per partition (optional; a refusal is a note, not a failure): at most {p['partitions_per_table']:,} partitions per "
                          f"table for parts, {p['column_partitions_per_table']:,} for column sizes, the highest partition ids first, and "
                          f"{p['partition_rows']:,} rows in all for each; fewer per table when the partition counts say that would not fit.",
                          highlight=False)
        if "B" in tiers and p["spread"] != "off":
            console.print(f"  ch.workload.spread: one form is sent, for the shapes ch.workload.top kept, 400 at a time. spread = {p['spread']}"
                          + (f": exact when those shapes ran at most {p['spread_exact_max_runs']:,} times in the window, else t-digest."
                             if p["spread"] == "auto" else "."), highlight=False)
        if "B" in tiers and p["selected"]:
            console.print(f"  ch.workload.selected: for the {p['selected_shapes']:,} heaviest shapes, over the most recent hours that hold about "
                          f"{p['selected_max_log_rows']:,} finished queries. The `_arrays` form is tried only when the server has no ProfileEvents map.",
                          highlight=False)
        if "B" in tiers and p["selected"]:
            console.print("  ch.workload.selected also returns the parts and marks each run chose from (SelectedPartsTotal, SelectedMarksTotal) "
                          "and the ranges it selected, from the same ProfileEvents read: null, with a note, where the server does not count them.",
                          highlight=False)
        if "B" in tiers and p["spread"] != "off":
            console.print("  ch.workload.spread also sums the rows and bytes read by the runs that returned nothing and by the others "
                          "(no other column is read for them).", highlight=False)
        if "B" in tiers and p["columns"]:
            console.print(f"  ch.workload.columns: for the shapes ch.workload.top kept, 400 at a time; at most {p['columns_per_shape']:,} column names "
                          "and as many projection names per shape (db_pull.columns_per_shape). Database prefixes are removed before anything is "
                          "written; `codecop push` may send the names as table.column.", highlight=False)
        if "B" in tiers and p["repeats"]:
            console.print(f"  ch.workload.repeats: for the shapes ch.workload.top kept, 400 at a time, over the most recent hours that hold about "
                          f"{p['repeats_max_log_rows']:,} finished queries (db_pull.repeats_max_log_rows): it reads every run's text, and returns two "
                          "counts per shape. Stopped by a limit, it is tried once more over a quarter of those hours.", highlight=False)
        if "B" in tiers and p["minutes"]:
            rows, size = minutes_size(p, hours)
            console.print(f"  ch.workload.minutes: for the {p['minutes_shapes']:,} heaviest shapes by bytes read, in batches whose rows fit the "
                          f"statement's result rows; at most {p['minutes_max_rows']:,} rows in all (db_pull.minutes_max_rows). Over {hours} h: at most "
                          f"{rows:,} rows, about {_bytes(size)} in db_workload.json when every shape runs every minute (less for quieter ones). "
                          "Stays on this machine.", highlight=False)
        if "B" in tiers and p["inserts"]:
            console.print(f"  ch.workload.inserts: one request over the same window, at most {p['inserts_tables']:,} tables (db_pull.inserts_tables).",
                          highlight=False)
        if "A" in tiers and p["partition_detail"]:
            console.print("  ch.catalog.partition_parts also returns when each partition's parts last changed (first and last modification "
                          "time). Partition ids and times stay on this machine.", highlight=False)
        if "B" in tiers:
            console.print(f"  ch.workload.texts: each normalized text is cut at text_chars = {p['text_max_chars']:,} characters (db_pull.text_max_chars).",
                          highlight=False)
            on = [k for k in ("tags", "comments", "clients") if p.get(k)]
            if on:
                console.print("  " + ", ".join(f"ch.workload.{k}" for k in on) + " (optional; a refusal is a note, not a failure): for the shapes "
                              "ch.workload.top kept, 400 at a time, over the same window. What leaves this machine on `codecop push`: "
                              + ("the tags only (text matching codecop:<tag>), as the link from a statement to its call site; " if "tags" in on else "")
                              + "the labels and client names never (they stay in db_workload.json).", highlight=False)
    else:
        console.print("  Before any statement the session is made read-only: " + "; ".join(realdb_pg_setup()), markup=False, highlight=False)
        if plans:
            console.print("  --plans: for each of the heaviest SELECTs in pg_stat_statements, `EXPLAIN (GENERIC_PLAN, FORMAT JSON) <its "
                          "normalized text>` (PostgreSQL 16+, planned and never executed).", markup=False, highlight=False)
    if sample:
        console.print("  --sample: per chosen table one `SELECT count(), uniqCombined(col)..., min/max of date columns` and up to six "
                      "`top-10 share` statements, each capped at --sample-rows rows read. Built from catalog identifiers.",
                      markup=False, highlight=False)


def realdb_pg_setup() -> tuple[str, ...]:
    from .realdb.postgres import SESSION_SETUP
    return SESSION_SETUP


def print_capabilities(rows: list[tuple[realdb.Connection, dict | None, str]]) -> None:
    table = Table(title="What each connection allows", title_justify="left")
    for col in ("connection", "server", "TLS", "read-only enforced", "catalog (A)", "workload (B)", "plans (C)", "account could write", "notes"):
        table.add_column(col, overflow="fold")
    for conn, cap, error in rows:
        if cap is None:
            table.add_row(conn.label, "-", f"asked for: {tls_planned(conn)}", "-", "-", "-", "-", "-", f"[red]{error}[/red]")
            continue
        could = cap.get("account_can_write")
        tls = cap.get("tls") or "; ".join(cap.get("transport") or []) or "-"
        notes = list(conn.notes) + [f"limit not accepted: {x}" for x in cap.get("limits_refused") or []]
        if cap.get("is_replica"):
            notes.append("a replica")
        table.add_row(
            conn.label, f"{cap['engine']} {cap['version']}", tls,
            "[green]yes[/green]" if cap["read_only_enforced"] else "[red]NO[/red]",
            "yes" if cap["catalog"] else "no", cap["workload_source"] if cap["workload"] else f"no: {cap['workload_source']}",
            cap["plans"], "unknown" if could is None else ("[yellow]yes[/yellow]: " + ", ".join(cap.get("write_access_kinds") or [])) if could else "no",
            "; ".join(n for n in notes if n))
    console.print(table)
    from .grantscript import print_hint
    print_hint(rows, console)


def print_audit(audits: list[Audit], out_dir: Path | None) -> None:
    table = Table(title="What was sent to the databases", title_justify="left")
    for col in ("connection", "statements", "refused", "time", "rows returned", "rows read (server)", "bytes read (server)", "by tier"):
        table.add_column(col, justify="right" if col not in ("connection", "by tier") else "left")
    for a in audits:
        s = a.summary()
        reads = a.connection.engine == "clickhouse"
        table.add_row(a.connection.label, str(s["statements"]), str(s["failed"]), f"{s['duration_ms'] / 1000:.1f} s", f"{s['rows_returned']:,}",
                      _human(s["read_rows"]) if reads else "not reported", _bytes(s["read_bytes"]) if reads else "not reported",
                      ", ".join(f"{t}: {n}" for t, n in s["by_tier"].items()))
    console.print(table)
    if out_dir is not None and any(a.summary()["statements"] for a in audits):
        console.print(f"Every statement is listed in [bold]{out_dir / AUDIT_FILE}[/bold].")


ERROR_KINDS = (("tls", r"certificate|ssl|tls"), ("auth", r"auth|password|denied for user|not allowed|code: 516|code: 192"),
               ("timeout", r"timed? ?out|timeout"), ("unreachable", r"refused|unreachable|resolve|name or service|no route|connect"),
               ("read_only", r"read-only|readonly"))


def error_kind(text: str) -> str:
    """A fixed word for why a connection failed, for machines: tls, auth, timeout, unreachable, read_only or other."""
    import re
    low = (text or "").lower()
    return next((kind for kind, pattern in ERROR_KINDS if re.search(pattern, low)), "other")


def check_document(rows: list[tuple[realdb.Connection, dict | None, str]]) -> dict:
    """`codecop db check --json`: per connection label, whether it connected, why not (a fixed word only, never the error
    text), and the capability check as reader.check() returned it. No host, user, password or database name."""
    out = {"schema_version": 1, "tool_version": __version__, "generated_at": _stamp(), "connections": {}}
    for conn, cap, error in rows:
        out["connections"][conn.name] = {"ok": cap is not None, "error_kind": error_kind(error) if cap is None else "",
                                         "capabilities": cap}
    return out


@db_app.command()
def check(
    path: Path = typer.Argument(Path("."), help="Repository (for codecop.toml and the default out dir)."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help=ENV_HELP),
    engine: Optional[str] = typer.Option(None, "--engine", help="Only connections of this engine: clickhouse or postgres."),
    connection: list[str] = typer.Option([], "--connection", help="Only this connection (as named in the table). Repeatable."),
    maps: list[str] = typer.Option([], "--map", help=MAP_HELP),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory for the audit file. Default: its out dir in CodeCop's state dir, outside the repository"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the statements and stop, without connecting."),
    tls_no_verify: bool = typer.Option(False, "--tls-no-verify", help=TLS_NO_VERIFY_HELP),
    tls_ca_file: Optional[Path] = typer.Option(None, "--tls-ca-file", help=TLS_CA_HELP),
    json_out: Optional[Path] = typer.Option(None, "--json", help="Also write what each connection allows as JSON to this file "
                                            "(no host, user or database name: the connection's name and the server's answers)."),
) -> None:
    """Connect, verify that read-only is enforced by the server, and show what the account can see. The TLS column says how
    the server's certificate was checked; db_audit.jsonl says it on every line (`tls`)."""
    root = path.resolve()
    out_dir = out or (statedir.default_out(root))
    conns = connections(root, env_file, maps, engine, connection, tls_no_verify=tls_no_verify, tls_ca_file=tls_ca_file)
    if dry_run:
        for conn in conns:
            print_statements(conn, {"check"}, plans=False, sample=False)
        return
    rows, audits = [], []
    for conn in conns:
        audit = Audit(out_dir, conn)
        audits.append(audit)
        try:
            with realdb.open_reader(conn, audit) as reader:
                rows.append((conn, reader.check(), ""))
        except DbError as e:
            rows.append((conn, None, str(e)[:160]))
    print_capabilities(rows)
    print_audit(audits, out_dir)
    if isinstance(json_out, Path):
        write_json(json_out, check_document(rows))
    if any(cap is not None and not cap["read_only_enforced"] for _, cap, _ in rows):
        err.print("[red]A server did not confirm read-only.[/red] Nothing else will be sent to it.")
        raise typer.Exit(1)
    if all(cap is None for _, cap, _ in rows):
        raise typer.Exit(1)


RATIO_COLUMNS = ("rows read / run", "returned / run", "read per returned", "bytes per row read", "shape")


def ratio_cells(q: dict) -> list[str]:
    """What one run reads against what it returns: the absolutes, the two ratios, and whether the shape is an aggregate."""
    per = q.get("rows_read_per_row_returned")
    return [_human(q.get("rows_read_per_run")), _human(q.get("rows_returned_per_run")), f"{_human(per)}x" if per is not None else "-",
            _bytes(q.get("bytes_read_per_row_read")), {"group_by": "aggregate (GROUP BY)", "count": "aggregate (count)",
                                                        "aggregate": "aggregate"}.get(q.get("aggregate_kind"), "")]


def partition_cell(conn: dict) -> str:
    """What the per-partition statements returned for one connection, in counts."""
    d = conn.get("partition_detail") or {}
    bits = []
    if d.get("parts"):
        bits.append(f"parts: {d['parts']['rows']:,} partitions of {d['parts']['tables']:,} tables")
    if d.get("columns"):
        bits.append(f"column sizes: {d['columns']['rows']:,} cells of {d['columns']['tables']:,} tables")
    return "; ".join(bits) or "-"


def _stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # whole or not at all: the engines of a scan side by side match the same pull (db_match.json) and read it while one writes
    import os
    import threading
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(realdb.compact_json(data))
    tmp.replace(path)


def load_workload(out_dir: Path) -> dict:
    """db_workload.json, with query texts repaired when an older pull masked an ordinary word in them (see facts.masked_word)."""
    from .realdb import facts as facts_mod

    workload = json.loads((out_dir / WORKLOAD_FILE).read_text())
    catalog_path = out_dir / CATALOG_FILE
    catalog = json.loads(catalog_path.read_text()) if catalog_path.exists() else None
    word = facts_mod.masked_word(catalog) or facts_mod.masked_word_in_workload(workload, catalog)
    if word:
        for w in (workload.get("connections") or {}).values():
            for q in w.get("queries") or []:
                q["text"] = facts_mod.unmask(q.get("text") or "", word)
    return workload


def run_match(out_dir: Path, quiet: bool = False) -> dict | None:
    """Match db_workload.json to inventory.json and write db_match.json. Local only."""
    from .realdb import match as match_mod

    inv_path, work_path = out_dir / "inventory.json", out_dir / WORKLOAD_FILE
    if not inv_path.exists() or not work_path.exists():
        return None
    inventory, workload = json.loads(inv_path.read_text()), load_workload(out_dir)
    result = {"schema_version": 1, "tool_version": __version__, "generated_at": _stamp(), "engines": {}}
    for name, w in (workload.get("connections") or {}).items():
        if not w.get("queries"):
            continue
        m = match_mod.match(inventory, w, engine=w["engine"])
        m["connection"] = name
        prior = result["engines"].get(w["engine"])
        if prior is None or m["workload"]["read_bytes"] > prior["workload"]["read_bytes"]:
            result["engines"][w["engine"]] = m
    write_json(out_dir / MATCH_FILE, result)
    if not quiet:
        table = Table(title="Real workload matched to call sites", title_justify="left")
        for col in ("engine", "window", "shapes", "exact", "template", "part", "likely", "none", "share of read bytes matched (sure)", "sites with real load"):
            table.add_column(col, justify="left" if col in ("engine", "window") else "right")
        for eng, m in result["engines"].items():
            r = m["rates"]
            n = m["workload"]["shapes_with_text"]
            table.add_row(eng, f"{m['window_hours']} h" if m["window_hours"] else "since reset", str(n), str(r["exact"]["shapes"]),
                          str(r["template"]["shapes"]), str(r["part"]["shapes"]), str(r["likely"]["shapes"]), str(n - r["any"]["shapes"]),
                          f"{r['sure']['share_of_all_read_bytes']:.1%} of all, {r['sure']['share_of_top_read_bytes']:.1%} of the top shapes",
                          str(sum(m["sites_matched"].values())))
        console.print(table)
        for eng, m in result["engines"].items():
            if m.get("sites_without_text"):
                console.print(f"  {eng}: {m['sites_without_text']:,} call sites hold no SQL text (an unresolved argument or a wrapper's "
                              "parameter): nothing to match them with.", highlight=False)
    return result


def print_lock_statements(conn: realdb.Connection, settings: dict) -> None:
    """--dry-run --watch-locks: the lock statements with their limits, and the sampling plan."""
    from .realdb import locks as locks_mod
    console.print(f"\n[bold]{conn.label}[/bold]: --watch-locks would also send (not connecting)")
    for s in locks_mod.planned(conn.engine, settings):
        lim = s.limits
        console.print(f"  [bold]{s.id}[/bold] (lock evidence{', optional' if s.optional else ''}): {s.purpose}", markup=True, highlight=False)
        console.print(f"    limits: {lim.seconds}s, {lim.rows_to_read:,} rows to read, {_bytes(lim.bytes_to_read)} to read, "
                      f"{lim.result_rows:,} result rows, {_bytes(lim.memory_bytes)} memory, {lim.threads} threads", highlight=False)
        console.print("    " + " ".join(s.sql.split()), markup=False, highlight=False, soft_wrap=True)
    if conn.engine == "clickhouse":
        console.print(f"  --watch-locks on ClickHouse: each statement once; mutations, the part log and refused inserts over the last "
                      f"{settings['watch_days']} days (db_pull.watch_days); merges are what runs at that moment. Counts and table names only.",
                      markup=False, highlight=False)
    else:
        console.print("  On PostgreSQL 13 the `_v13` forms are sent instead (no statement ids, no wait start, no session counters).",
                      markup=False, highlight=False)
        console.print("  " + locks_mod.plan_text(settings), markup=False, highlight=False)


def print_locks(out_dir: Path, doc: dict, workload: dict | None) -> None:
    from .realdb import locks as locks_mod
    locks_mod.link_workload(doc, workload)
    write_json(out_dir / locks_mod.LOCKS_FILE, doc)
    table = Table(title="Lock evidence (--watch-locks)", title_justify="left")
    for col in ("connection", "samples", "with a lock wait", "idle in transaction", "blocking pairs", "deadlocks in window",
                "FK without index", "notes"):
        table.add_column(col, justify="left" if col in ("connection", "notes") else "right", overflow="fold")
    for name, c in doc["connections"].items():
        if c.get("engine") == "clickhouse":
            table.add_row(name, "once", "-", "-", "-", "-", "-",
                          f"most active parts in a partition: {c.get('max_active_parts_per_partition', 0):,}; "
                          f"running mutations: {sum(int(m.get('running') or 0) for m in c.get('mutations') or []):,}; "
                          + "; ".join(c.get("notes") or []))
            continue
        table.add_row(name, f"{c['samples']:,} over {c['window_s']:g} s", f"{c['lock_wait_samples']:,}", f"{c['idle_in_tx_samples']:,}",
                      f"{len(c['blocking_pairs']):,}", str((c.get("counters_delta") or {}).get("deadlocks", "-")),
                      f"{len(c['fk_without_index']):,}", "; ".join(c.get("notes") or []))
    console.print(table)
    pg = any(c.get("engine") != "clickhouse" for c in doc["connections"].values())
    console.print(f"Written to [bold]{out_dir / locks_mod.LOCKS_FILE}[/bold] (stays on this machine)."
                  + (" pg_stat_activity is point-in-time: a wait shorter than the interval is seen only by chance; none seen does not "
                     "prove there is none." if pg else ""))


LOCALITY_STATUS = {"answered": "answered", "planned": "planned", "refused": "not judged (refused)", "over_budget": "not sent (budget)",
                   "not_counted": "not counted", "nothing_to_gain": "nothing to gain (no statement)"}


def _advisor_ch(out_dir: Path) -> dict | None:
    """The ClickHouse advisor's document from advisor.json (`codecop advise` writes it), or None."""
    from . import advisors
    stage = advisors.load(out_dir)
    return advisors.doc_of(stage, "clickhouse") if stage else None


def locality_step(reader, conn: realdb.Connection, out_dir: Path, catalog_conn: dict | None, settings: dict) -> dict | None:
    """`--locality`: count the ClickHouse advisor's candidates on production (realdb/locality.py) and write db_locality.json
    (local only). Needs advisor.json (`codecop advise`) and the pulled catalog. With the reader's dry_run nothing is sent:
    the plan and its planned cost are printed."""
    from .realdb import locality
    doc = _advisor_ch(out_dir)
    if conn.engine != "clickhouse":
        return None
    if doc is None or not doc.get("table_suggestions"):
        err.print(f"[yellow]{conn.label}: no ClickHouse candidates in {out_dir / 'advisor.json'}: run `codecop advise` first; nothing counted.[/yellow]")
        return None
    if catalog_conn is None:
        err.print(f"[yellow]{conn.label}: no pulled catalog for this connection: nothing counted.[/yellow]")
        return None
    err.print(f"[dim]  {conn.label}: locality (counts on production)[/dim]")
    result = locality.run(reader, doc, {"connections": {conn.name: catalog_conn}}, settings, log=lambda m: err.print(f"[dim]    {m}[/dim]"))
    result["connection"] = conn.name
    print_locality(result)
    if not result["dry_run"]:
        write_json(out_dir / locality.FILE, result)
        console.print(f"Locality: [bold]{out_dir / locality.FILE}[/bold] (counts only; part names never leave this machine). "
                      "`codecop advise` or `codecop report` reads it.")
    return result


def print_locality(result: dict) -> None:
    table = Table(title="Locality: candidates counted on production" + (" (planned, nothing sent)" if result.get("dry_run") else ""),
                  title_justify="left")
    for col in ("suggestion", "kind", "table", "statement", "parts", "rows of parts", "planned CPU (est.)", "status", "answer", "server cost"):
        table.add_column(col, overflow="fold", justify="right" if col in ("parts", "rows of parts", "planned CPU (est.)") else "left")
    from .realdb import locality
    small = [r for r in result["results"] if r["status"] == "nothing_to_gain"]
    for r in result["results"]:
        if r["status"] == "nothing_to_gain":
            continue            # one line below
        read = locality.read(r, result["budget"].get("draws") or 3)
        sp = (read or {}).get("spread") or {}
        answer = (f"x{read['ratio']:g} (x{sp.get('draw_min')}–x{sp.get('draw_max')})" + (f", floor x{read['floor']:g}" if read.get("floor") is not None else "")
                  if read and read.get("ratio") is not None else "")
        c = r.get("cost") or {}
        cost = (f"{c['cpu_s_server']:.1f} CPU-s, {_human(c.get('read_rows'))} rows, {_bytes(c.get('memory_bytes'))}" if c.get("cpu_s_server") is not None
                else f"≤ {c['cpu_s_upper_bound']:.1f} CPU-s (wall x threads)" if c.get("cpu_s_upper_bound") is not None else "")
        p = r.get("parts") or {}
        table.add_row(r["suggestion"], r["kind"], r["table"], r["statement_id"].removeprefix("ch.locality."), str(p.get("parts", "")),
                      _human(p.get("rows")) if p else "", f"{(r.get('planned') or {}).get('cpu_s_estimate', 0):.1f} s" if r.get("planned") else "",
                      LOCALITY_STATUS.get(r["status"], r["status"]) + (f": {r['reason']}" if r.get("reason") else "")
                      + (f" (shared with {r['shared_with']}: no statement of its own)" if r.get("shared_with") else ""), answer, cost)
    console.print(table)
    b, s = result["budget"], result.get("spent") or {}
    planned = [r for r in result["results"] if r.get("planned") and r["status"] in ("planned", "answered") and not r.get("shared_with")]
    if small:
        console.print(f"  nothing to gain, no statement sent: {len(small)} candidate(s) on {len({r['table'] for r in small})} table(s) under "
                      f"db_pull.locality_min_table_rows rows (read whole in a few granules)", highlight=False)
    console.print(f"  budget: {b['rows_per_statement']:,} rows of parts a statement (read 3-4x), {b['max_statements']} statements, "
                  f"{b['cpu_seconds_total']:g} CPU-s in all (db_pull.locality_*). Planned: {len(planned)} statements, "
                  f"{sum(r['planned']['rows_read'] for r in planned):,} rows read, about {sum(r['planned']['cpu_s_estimate'] for r in planned):.0f} "
                  "CPU-s (an estimate)." + (f" Spent: {s.get('statements')} statements, server CPU "
                                           f"{s['cpu_s_server'] if s.get('cpu_s_server') is not None else '-'} s (upper bound {s.get('cpu_s_upper_bound')} s)."
                                           if not result.get("dry_run") else ""), highlight=False)
    aside: dict[str, int] = {}
    for r in result.get("set_aside") or []:
        aside[r["reason"]] = aside.get(r["reason"], 0) + 1
    if aside:
        console.print("  not counted: " + "; ".join(f"{n} {k.replace('_', ' ')}" for k, n in sorted(aside.items(), key=lambda x: -x[1])), highlight=False)
    for n in result.get("notes") or []:
        console.print(f"  {n}", markup=False, highlight=False)


def print_locality_statements() -> None:
    from .realdb import locality
    console.print("  --locality (reads table data; counts only leave the server; values hashed and compared in the server, probes drawn "
                  "in the statement, part names from system.parts; 2 threads, a memory cap and a time limit per statement):", highlight=False)
    for st in (locality.PARTS, locality.COST):
        console.print(f"  [bold]{st.id}[/bold]: {st.purpose}", highlight=False)
        console.print("    " + " ".join(st.sql.split()), markup=False, highlight=False, soft_wrap=True)
    for sid in locality.KINDS:
        console.print(f"  [bold]{sid}[/bold] (tier D, one per candidate): {locality.PURPOSE[sid]}", highlight=False)
        console.print("    " + " ".join(locality.TEMPLATES[sid].split()), markup=False, highlight=False, soft_wrap=True)


def _trial_step(reader, out_dir: Path, wanted: list[str], hours: int) -> None:
    """--trial-compare: each named trial (apply/trial/trials.json) compared in the query log; db_trial.json (local)."""
    from .realdb import locality
    path = out_dir / "apply" / "trial" / "trials.json"
    trials = {t["id"].upper(): t for t in json.loads(path.read_text())} if path.exists() else {}
    got = json.loads((out_dir / locality.TRIAL_FILE).read_text()) if (out_dir / locality.TRIAL_FILE).exists() else {"trials": {}}
    for w in wanted:
        t = trials.get(w.upper())
        if t is None:
            err.print(f"[yellow]{w}: no trial written for it ({path}); run `codecop apply --trial --finding {w}` first.[/yellow]")
            continue
        r = locality.trial_compare(reader, t, hours)
        got["trials"][t["fingerprint"] or t["id"]] = {**r, "id": t["id"], "window_hours": hours, "at": _stamp()}
        console.print(f"  trial {t['id']}: {r['status']}" + (f", marks selected x{r['ratio']} on runs that read only the trial partition "
                                                              f"({r['runs_trial']:,} runs after the build; "
                                                              + "; ".join(f"against {x['against']}" for x in r["statements"][:1]) + ")"
                                                              if r.get("ratio") is not None else f" ({r.get('reason')})"), highlight=False)
    write_json(out_dir / locality.TRIAL_FILE, got)


def _locality_only(out_dir: Path, conns: list[realdb.Connection], settings: dict, dry_run: bool, trials: list[str] | None = None,
                   hours: int = 24) -> None:
    """`codecop db pull --locality-only`: the read-only check, then the locality step on the catalog already pulled (or, with
    --trial-compare, the comparison of trials the user ran)."""
    cat = json.loads((out_dir / CATALOG_FILE).read_text()) if (out_dir / CATALOG_FILE).exists() else {}
    chs = [c for c in conns if c.engine == "clickhouse" and c.name in (cat.get("connections") or {})]
    if not chs:
        err.print(f"[red]No pulled ClickHouse catalog in {out_dir / CATALOG_FILE} for these connections.[/red] Run `codecop db pull` first.")
        raise typer.Exit(2)
    if dry_run:
        for conn in chs:
            console.print(f"\n[bold]{conn.label}[/bold]: would send these statements (not connecting)")
            print_locality_statements()
            with realdb.open_reader(conn, Audit(None, conn, dry_run=True), dry_run=True, settings=settings) as reader:
                locality_step(reader, conn, out_dir, cat["connections"][conn.name], settings)
        return
    caps, audits = [], []
    for conn in chs:
        audit = Audit(out_dir, conn)
        audits.append(audit)
        try:
            with realdb.open_reader(conn, audit, settings=settings) as reader:
                cap = reader.check()
                caps.append((conn, cap, ""))
                if not cap["read_only_enforced"]:
                    err.print(f"[red]{conn.label}: the server did not confirm read-only; skipped.[/red]")
                    continue
                if trials:
                    _trial_step(reader, out_dir, trials, hours)
                    continue
                locality_step(reader, conn, out_dir, cat["connections"][conn.name], settings)
        except DbError as e:
            if not any(c is conn for c, _, _ in caps):
                caps.append((conn, None, str(e)[:160]))
            else:
                err.print(f"[red]{conn.label}: {str(e)[:300]}[/red]")
    print_capabilities(caps)
    print_audit(audits, out_dir)


@db_app.command()
def pull(
    path: Path = typer.Argument(Path("."), help="Repository that was (or will be) scanned."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help=ENV_HELP),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory for db_catalog.json and db_workload.json. Default: its out dir in CodeCop's state dir, outside the repository"),
    engine: Optional[str] = typer.Option(None, "--engine", help="Only connections of this engine."),
    connection: list[str] = typer.Option([], "--connection", help="Only this connection. Repeatable."),
    maps: list[str] = typer.Option([], "--map", help=MAP_HELP),
    database: list[str] = typer.Option([], "--database", help="ClickHouse: describe this database (default: the one in the env file). PostgreSQL: also pull this "
                                        "database of the same server, stored as connection <name>:<database>. Repeatable."),
    hours: int = typer.Option(24, "--hours", help="Workload window: the last N hours of the query log (ClickHouse). At most 168."),
    top: int = typer.Option(500, "--top", help="Query shapes to keep per ranking (by bytes read, by executions, by time)."),
    max_log_rows: int = typer.Option(20_000_000, "--max-log-rows", help="Shrink the window until the query log holds at most this many rows."),
    workload: bool = typer.Option(True, "--workload/--no-workload", help="Tier B: aggregate the query log."),
    plans: bool = typer.Option(False, "--plans", help="Tier C, PostgreSQL 16+: EXPLAIN (GENERIC_PLAN) the heaviest SELECTs. Planned, never executed."),
    sample: bool = typer.Option(False, "--sample", help="Tier D: read a capped sample of table data for column statistics. Off by default."),
    sample_rows: int = typer.Option(1_000_000, "--sample-rows", help="Rows a sampling statement may read."),
    sample_table: list[str] = typer.Option([], "--sample-table", help="Sample only this table. Repeatable. Default: the ten largest."),
    partition_detail: Optional[bool] = typer.Option(None, "--partition-detail/--no-partition-detail", help="ClickHouse, tier A: parts and "
                                                    "column sizes per partition (no data values). Default: on, or partition_detail under "
                                                    "[db_pull] in codecop.toml."),
    spread: Optional[str] = typer.Option(None, "--spread", help="ClickHouse, tier B: quantiles of rows and bytes read per query shape: "
                                         "auto, exact, tdigest or off. Default: auto, or spread under [db_pull] in codecop.toml."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the statements and stop, without connecting."),
    tls_no_verify: bool = typer.Option(False, "--tls-no-verify", help=TLS_NO_VERIFY_HELP),
    tls_ca_file: Optional[Path] = typer.Option(None, "--tls-ca-file", help=TLS_CA_HELP),
    max_tables: int = typer.Option(0, "--max-tables", help="Keep only the N largest tables of each connection (by rows). 0: all."),
    watch_locks: bool = typer.Option(False, "--watch-locks", help="Also gather lock and contention evidence into db_locks.json: "
                                     "PostgreSQL, a sampled watch of pg_stat_activity and pg_locks (db_pull.watch_samples x "
                                     "db_pull.watch_interval_ms, default 60 x 2 s) plus deadlock counters, settings and foreign keys "
                                     "without an index; ClickHouse, mutations, merges, parts and refused inserts once. Counts only."),
    locality: bool = typer.Option(False, "--locality", help="ClickHouse: count the advisor's skip indexes, projections and re-keys on "
                                  "production by aggregates (advisor.json from `codecop advise`). Reads table data inside a row and CPU "
                                  "budget; counts only leave the server. --dry-run lists the statements with their planned cost."),
    locality_only: bool = typer.Option(False, "--locality-only", help="Only the locality step, on the catalog already pulled "
                                       "(db_catalog.json): no catalog or workload is read again."),
    trial_compare: list[str] = typer.Option([], "--trial-compare", help="With --locality-only: after `codecop apply --trial` was run by "
                                            "you, compare marks per run inside the trial partition with a neighbour, from the query log "
                                            "(TS-003). Repeatable. Over --hours."),
) -> None:
    """Pull the real catalog (tier A) and workload (tier B) into the out dir. Read-only, limited, audited.

    Settings under the db_pull table of codecop.toml (caps on what is asked for and kept; the defaults are generous):
    partition_detail (true), partitions_per_table (1000), column_partitions_per_table (120), partition_rows (150000),
    spread (auto), spread_exact_max_runs (10000000), selected (true), selected_shapes (400), selected_max_log_rows (500000),
    text_max_chars (a normalized query text is cut at this many characters, 100000), tags (call-site tags from log_comment, true),
    comments (the application's own log_comment labels, kept on this machine, true), clients (driver and tool names, kept on this
    machine, true), columns (columns read and projections used per shape, true), columns_per_shape (200), repeats (runs per distinct
    statement, true), repeats_max_log_rows (500000), minutes (runs per minute, kept on this machine, true), minutes_shapes (200),
    minutes_max_rows (500000), inserts (inserts per table, true), inserts_tables (5000); with --watch-locks: watch_samples (60),
    watch_interval_ms (2000), watch_days (ClickHouse window, 7).
    What one statement may cost the server: a table db_pull.limits.<statement id or the start of one> with any of seconds,
    rows_to_read, bytes_to_read, result_rows, memory_bytes, threads. --dry-run prints the limits in force.

    \b
    --locality (ClickHouse): locality (true: a scan given --env-file counts too; false: never), locality_rows_per_statement
    (5000000), locality_max_statements (200), locality_cpu_seconds_total (120), locality_min_table_rows (32768), locality_probes (63), locality_draws (3),
    locality_window_hours (168), locality_cpu_ns_per_row (1000, for the planned cost), locality_max_parts (2000),
    locality_parts_per_statement (256), locality_log_wait_s (10)."""
    root = path.resolve()
    out_dir = out or (statedir.default_out(root))
    conns = connections(root, env_file, maps, engine, connection, tls_no_verify=tls_no_verify, tls_ca_file=tls_ca_file)
    conns = every_database(conns, database)
    try:
        settings = realdb.pull_settings(realdb.load_toml_db(root), partition_detail=partition_detail, spread=spread)
    except DbError as e:
        err.print(f"[red]{e}[/red]")
        raise typer.Exit(2)
    tiers = {"check", "A"} | ({"B"} if workload else set())
    locality = bool(locality is True or locality_only is True)
    if locality_only is True:
        return _locality_only(out_dir, conns, settings, dry_run is True,
                              trials=[t for t in trial_compare if isinstance(t, str)] if isinstance(trial_compare, list) else [],
                              hours=max(1, min(hours, 168)) if isinstance(hours, int) else 24)
    if dry_run:
        for conn in conns:
            print_statements(conn, tiers, plans=plans, sample=sample, settings=settings, hours=max(1, min(hours, 168)))
            if watch_locks is True:
                print_lock_statements(conn, settings)
            if locality and conn.engine == "clickhouse":
                print_locality_statements()
                cat = json.loads((out_dir / CATALOG_FILE).read_text()) if (out_dir / CATALOG_FILE).exists() else {}
                c = (cat.get("connections") or {}).get(conn.name)
                if c is None:
                    console.print("  --locality: the planned statements per candidate need a pulled catalog (db_catalog.json) and advisor.json.",
                                  highlight=False)
                else:
                    with realdb.open_reader(conn, Audit(None, conn, dry_run=True), dry_run=True, settings=settings) as reader:
                        locality_step(reader, conn, out_dir, c, settings)
        return
    hours = max(1, min(hours, 168))
    catalog = {"schema_version": 1, "tool_version": __version__, "generated_at": _stamp(), "connections": {}}
    work = {"schema_version": 1, "tool_version": __version__, "generated_at": _stamp(), "connections": {}}
    samples = {"schema_version": 1, "tool_version": __version__, "generated_at": _stamp(), "connections": {}}
    caps, audits = [], []
    locks_doc = {"schema_version": 1, "tool_version": __version__, "generated_at": _stamp(), "connections": {}}
    for conn in conns:
        audit = Audit(out_dir, conn)
        audits.append(audit)
        try:
            with realdb.open_reader(conn, audit, settings=settings) as reader:
                cap = reader.check()
                caps.append((conn, cap, ""))
                if not cap["read_only_enforced"]:
                    err.print(f"[red]{conn.label}: the server did not confirm read-only; skipped.[/red]")
                    continue
                meta = {"engine": conn.engine, "source": conn.source, "version": cap["version"], "capabilities": cap}
                if cap["catalog"]:
                    err.print(f"[dim]  {conn.label}: catalog[/dim]")
                    cat = reader.catalog(databases=database or None)
                    if isinstance(max_tables, int) and 0 < max_tables < len(cat.get("tables") or []):
                        cat["tables_left_out"] = len(cat["tables"]) - max_tables
                        cat["tables"] = sorted(cat["tables"], key=lambda t: -(t.get("rows") or 0))[:max_tables]
                        err.print(f"[yellow]{conn.label}: kept the {max_tables} largest tables, {cat['tables_left_out']} left out "
                                  "(the allowance for a stored connection).[/yellow]")
                    catalog["connections"][conn.name] = {**meta, **cat}
                if workload and cap["workload"]:
                    err.print(f"[dim]  {conn.label}: workload[/dim]")
                    try:
                        w = reader.workload(hours=hours, top=top, max_queries=max_log_rows)
                    except Refused as e:
                        w = {"engine": conn.engine, "available": False, "reason": str(e)[:300], "queries": []}
                        err.print(f"[yellow]{conn.label}: the workload could not be read within the limits: {str(e)[:200]}[/yellow]")
                    if plans and w.get("queries"):
                        w["plans"] = reader.plans(w)
                    work["connections"][conn.name] = {"engine": conn.engine, "source": conn.source, "version": cap["version"], **w}
                elif workload:
                    work["connections"][conn.name] = {"engine": conn.engine, "source": conn.source, "version": cap["version"],
                                                      "available": False, "reason": cap["workload_source"], "queries": []}
                if locality and conn.engine == "clickhouse" and conn.name in catalog["connections"]:
                    write_json(out_dir / CATALOG_FILE, catalog)        # the advisor may read it next; written again below
                    locality_step(reader, conn, out_dir, catalog["connections"][conn.name], settings)
                if sample and conn.name in catalog["connections"]:
                    from .realdb import sample as sample_mod
                    err.print(f"[dim]  {conn.label}: sampling (tier D)[/dim]")
                    samples["connections"][conn.name] = sample_mod.run(reader, catalog["connections"][conn.name],
                                                                       tables=sample_table or None, rows=sample_rows)
                if watch_locks is True:
                    from .realdb import locks as locks_mod
                    if conn.engine == "clickhouse":
                        err.print(f"[dim]  {conn.label}: lock evidence (mutations, merges, parts)[/dim]")
                        got = locks_mod.evidence_clickhouse(reader, settings)
                    else:
                        err.print(f"[dim]  {conn.label}: watching locks, {settings['watch_samples']} samples "
                                  f"{settings['watch_interval_ms'] / 1000:g} s apart[/dim]")
                        got = locks_mod.watch_postgres(reader, settings, log=lambda t: err.print(f"[dim]    {t}[/dim]"))
                    locks_doc["connections"][conn.name] = {"source": conn.source, "version": cap["version"], **got}
        except DbError as e:
            if not any(c is conn for c, _, _ in caps):
                caps.append((conn, None, str(e)[:160]))
            else:
                err.print(f"[red]{conn.label}: {str(e)[:300]}[/red]")
    print_capabilities(caps)
    if catalog["connections"]:
        write_json(out_dir / CATALOG_FILE, catalog)
        table = Table(title="Catalog (tier A)", title_justify="left")
        for col in ("connection", "tables", "rows", "on disk", "largest table", "per partition"):
            table.add_column(col, justify="left" if col in ("connection", "largest table", "per partition") else "right", overflow="fold")
        for name, c in catalog["connections"].items():
            tables = c["tables"]
            big = max(tables, key=lambda t: t.get("bytes_on_disk") or 0, default=None)
            table.add_row(name, f"{len(tables):,}", _human(sum(t.get("rows") or 0 for t in tables)),
                          _bytes(sum(t.get("bytes_on_disk") or 0 for t in tables)),
                          f"{big['name']} ({_human(big.get('rows'))} rows, {_bytes(big.get('bytes_on_disk'))})" if big else "-",
                          partition_cell(c))
        console.print(table)
        for name, c in catalog["connections"].items():
            for note in c.get("notes") or []:
                console.print(f"  {name}: {note}", markup=False, highlight=False)
    if work["connections"]:
        if (out_dir / WORKLOAD_FILE).exists():
            # the previous pull is kept: a server whose log holds an hour gives a day of shapes over a day of pulls
            snaps = out_dir / "db_snapshots"
            snaps.mkdir(exist_ok=True)
            prev = out_dir / WORKLOAD_FILE
            stamp = re.sub(r"\W", "", str(json.loads(prev.read_text()).get("generated_at") or "earlier"))[:15]
            prev.replace(snaps / f"db_workload-{stamp}.json")
        write_json(out_dir / WORKLOAD_FILE, work)
        table = Table(title="Workload (tier B)", title_justify="left")
        for col in ("connection", "source", "window", "SELECT executions", "shapes", "bytes read", "shapes kept", "notes"):
            table.add_column(col, justify="left" if col in ("connection", "source", "notes") else "right", overflow="fold")
        for name, w in work["connections"].items():
            if not w.get("queries") and w.get("available") is False:
                table.add_row(name, "-", "-", "-", "-", "-", "-", f"unavailable: {w.get('reason', '')}")
                continue
            t = w["totals"]["select"]
            table.add_row(name, w.get("source", ""), f"{w['window_hours']} h" if w.get("window_hours") else f"since {str(w.get('since', ''))[:10] or 'reset'}",
                          _human(t["executions"]), _human(t["shapes"]), _bytes(t["read_bytes"]), str(len(w["queries"])), "; ".join(w.get("notes") or []))
        console.print(table)
    if samples["connections"]:
        write_json(out_dir / SAMPLE_FILE, samples)
    if locks_doc["connections"]:
        print_locks(out_dir, locks_doc, work if work["connections"] else (load_workload(out_dir) if (out_dir / WORKLOAD_FILE).exists() else None))
    run_match(out_dir)
    print_audit(audits, out_dir)
    console.print("Stays on this machine: table definitions, database and account names, labels and client names, partition ids and times, "
                  "runs per minute. `codecop push` sends counts and sizes, the column and projection names a call site reads (table.column), the "
                  "call-site tags, and the normalized text of the statements (every value is `?`, database prefixes removed; "
                  "[push] observed_text = false keeps the text here).")


@db_app.command()
def match(
    path: Path = typer.Argument(Path("."), help="Repository that was scanned."),
    out: Optional[Path] = typer.Option(None, "--out", help="Directory holding inventory.json and db_workload.json. Default: its out dir in CodeCop's state dir, outside the repository"),
    limit: int = typer.Option(20, "--limit", help="Heaviest real queries to list."),
    inventory: list[Path] = typer.Option([], "--inventory", help="Match the same workload against another repository too: its out dir "
                                         "(or its inventory.json). Repeatable. A database is usually shared by several repositories."),
) -> None:
    """Match the pulled workload to the repo's call sites (local: no database is contacted)."""
    root = path.resolve()
    out_dir = out or (statedir.default_out(root))
    if inventory:
        return match_all(out_dir, inventory, limit)
    result = run_match(out_dir)
    if result is None:
        err.print(f"[red]Need inventory.json and {WORKLOAD_FILE} in {out_dir}.[/red] Run `codecop discover` and `codecop db pull` first.")
        raise typer.Exit(2)
    sites = {c["id"]: c for c in json.loads((out_dir / "inventory.json").read_text())["call_sites"]}
    for eng, m in result["engines"].items():
        table = Table(title=f"Heaviest real {eng} queries by bytes read", title_justify="left")
        for col in ("#", "read", "share", "runs", "avg ms", *RATIO_COLUMNS, "tables", "match", "call site", "entry point"):
            table.add_column(col, overflow="fold", justify="right" if col in ("#", "read", "share", "runs", "avg ms", *RATIO_COLUMNS[:4]) else "left")
        total = m["workload"]["read_bytes"] or 1
        for q in sorted(m["queries"], key=lambda q: -q["read_bytes"])[:limit]:
            site = sites.get(q["site_ids"][0]) if q["site_ids"] else None
            origin = (site.get("origins") or [{}])[0] if site else {}
            more = f" +{len(q['site_ids']) - 1}" if len(q["site_ids"]) > 1 else ""
            table.add_row(str(q["rank_by_bytes"]), _bytes(q["read_bytes"]), f"{q['read_bytes'] / total:.1%}", _human(q["executions"]),
                          f"{q['avg_ms']:.0f}", *ratio_cells(q), ", ".join(q["tables"][:3]), q["match"],
                          f"{site['file']}:{site['line']}{more}" if site else "no call site in this repo",
                          f"{origin.get('kind', '')} {origin.get('name', '')}".strip() if site else "")
        console.print(table)
    console.print(f"Match: [bold]{out_dir / MATCH_FILE}[/bold]")


def match_all(out_dir: Path, others: list[Path], limit: int) -> None:
    """One workload, several repositories: each one's share, the union, and what no repository accounts for."""
    from .realdb import match as match_mod

    if not (out_dir / WORKLOAD_FILE).exists():
        err.print(f"[red]No {WORKLOAD_FILE} in {out_dir}.[/red] Run `codecop db pull` first.")
        raise typer.Exit(2)
    paths = ([out_dir / "inventory.json"] if (out_dir / "inventory.json").exists() else []) + [
        p / "inventory.json" if p.is_dir() else p for p in others]
    inventories: dict[str, dict] = {}
    for p in paths:
        if not p.exists():
            err.print(f"[red]No inventory at {p}.[/red]")
            raise typer.Exit(2)
        inv = json.loads(p.read_text())
        name = (inv.get("repo") or {}).get("name") or p.parent.name
        inventories[name if name not in inventories else f"{name} ({p.parent.name})"] = inv
    workload = load_workload(out_dir)
    result = {"schema_version": 1, "tool_version": __version__, "generated_at": _stamp(), "engines": {}}
    for w in (workload.get("connections") or {}).values():
        if w.get("queries") and w["engine"] not in result["engines"]:
            result["engines"][w["engine"]] = match_mod.match_many(inventories, w, engine=w["engine"])
    write_json(out_dir / "db_match_all.json", result)
    for eng, m in result["engines"].items():
        total = m["workload"].get("read_bytes") or 1
        table = Table(title=f"{eng}: one workload, {len(inventories)} repositories", title_justify="left")
        for col in ("repository", "sites matched (sure)", "bytes read matched (sure)", "part of a longer statement", "likely"):
            table.add_column(col, justify="left" if col == "repository" else "right")
        for name, r in m["repositories"].items():
            table.add_row(name, str(r["sites_matched"]["exact"] + r["sites_matched"]["template"]), f"{r['rates']['sure']['share_of_all_read_bytes']:.1%}",
                          f"{r['rates']['part']['share_of_all_read_bytes']:.1%}", f"{r['rates']['likely']['share_of_all_read_bytes']:.1%}")
        u = m["union"]
        table.add_row("[bold]all together[/bold]", "", f"[bold]{u['sure']['share_of_all_read_bytes']:.1%}[/bold]",
                      f"{u['part']['share_of_all_read_bytes']:.1%}", f"{u['likely']['share_of_all_read_bytes']:.1%}")
        table.add_row("no repository", "", f"{u['none']['share_of_all_read_bytes']:.1%}", "", "")
        console.print(table)
        rows = Table(title=f"Heaviest real {eng} queries no repository matches for sure", title_justify="left")
        for col in ("#", "read", "share", "runs", "avg ms", *RATIO_COLUMNS, "tables", "nearest", "where"):
            rows.add_column(col, overflow="fold", justify="right" if col in ("#", "read", "share", "runs", "avg ms", *RATIO_COLUMNS[:4]) else "left")
        for q in [q for q in m["queries"] if q["match"] not in ("exact", "template", "tag")][:limit]:
            rows.add_row(str(q["rank_by_bytes"]), _bytes(q["read_bytes"]), f"{q['read_bytes'] / total:.1%}", _human(q["executions"]),
                         f"{q['avg_ms']:.0f}", *ratio_cells(q), ", ".join(q["tables"][:3]), q["match"], "; ".join(q.get("sites") or [])[:120])
        console.print(rows)
    console.print(f"Match across repositories: [bold]{out_dir / 'db_match_all.json'}[/bold] (no query text in it)")
