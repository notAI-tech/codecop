"""`codecop apply --trial`: how to prove a ClickHouse skip index or projection on ONE production partition.
Text only: CodeCop never runs a write. You run the statements.

  1. ADD INDEX / ADD PROJECTION            metadata only: no part is rewritten, new parts get it as they are written
  2. MATERIALIZE ... IN PARTITION ID       builds it for one recent closed partition (a mutation of that partition's parts;
                                           index files only for a skip index, the data is hard-linked), with the build cost
                                           estimated from the sandbox's build and the partition's real size (an estimate)
  3. compare                               SelectedMarks per run of the statements it serves, runs inside the trial
                                           partition against runs inside a neighbouring one, from the query log: a follow-up
                                           `codecop db pull --locality-only --trial-compare <id>` reads it (counts only)
  4. DROP if no gain                       DROP INDEX / DROP PROJECTION (metadata, and a light mutation)

Runs that reach over the trial partition and an older one read both: the comparison counts only runs whose partitions
are exactly the trial partition (or exactly the neighbour). ADD INDEX is quick; MATERIALIZE of a partition of
millions of rows takes seconds and writes the index's size."""

from __future__ import annotations

import re
from pathlib import Path

from .common import APPLY_DIR, human_bytes, human_duration, real_table

TRIAL_DIR = "trial"
KINDS = ("skip_index", "projection", "aggregating_projection")


def _partitions(catalog: dict | None, table: str) -> tuple[str | None, str | None, dict]:
    """(trial partition id, neighbour partition id, sizes): the newest partition nothing writes to any more (by its parts'
    last change), and the one before it."""
    for conn in (catalog or {}).get("connections") or {}:
        c = catalog["connections"][conn]
        if c.get("engine") != "clickhouse":
            continue
        for t in c.get("tables") or []:
            if t.get("name") != table.split(".")[-1]:
                continue
            d = t.get("partition_parts") or {}
            ids = list(d.get("ids") or [])
            if not ids:
                return None, None, {}
            last = d.get("last_modified") or [None] * len(ids)
            newest = max((x for x in last if x), default=None)
            # closed: nothing changed it for a day before the newest change of the table (the newest when none is)
            i = next((k for k, x in enumerate(last) if newest and x and x < newest - 86400), 0)
            j = i + 1 if i + 1 < len(ids) else None
            return ids[i], (ids[j] if j is not None else None), {"rows": int((d.get("rows") or [0])[i] or 0),
                                                                 "parts": int((d.get("parts") or [0])[i] or 0),
                                                                 "marks": int((d.get("marks") or [0])[i] or 0),
                                                                 "database": t.get("database") or ""}
    return None, None, {}


def _build_estimate(s: dict, real: dict | None, part_rows: int) -> dict:
    """The MATERIALIZE of one partition: the sandbox's build time and size scaled by the partition's rows over the
    sandbox table's (an estimate; the server's own speed and load are not known)."""
    ed = s.get("engine_detail") or {}
    size = s.get("size") or {}
    sandbox_bytes = size.get("table_bytes_sandbox") or 0
    out: dict = {"basis": "estimate: the sandbox's build scaled by the partition's size"}
    if real and real.get("bytes_on_disk") and real.get("rows") and part_rows:
        part_bytes = real["bytes_on_disk"] * part_rows / real["rows"]
        share = part_bytes / sandbox_bytes if sandbox_bytes else None
        if share and ed.get("setup_s_sandbox"):
            out["seconds"] = round(float(ed["setup_s_sandbox"]) * share, 1)
        if share and size.get("bytes_sandbox"):
            out["bytes_written"] = int(size["bytes_sandbox"] * share)
        out["partition_bytes"] = int(part_bytes)
    return out


def plan(s: dict, doc: dict, catalog: dict | None) -> dict:
    """The trial of one suggestion: {id, table, partition, neighbour, sql: [..], compare, estimate, words}. The trial file
    stays on this machine (it names the database and partitions)."""
    ed = s.get("engine_detail") or {}
    table = s["table"]
    pid, neighbour, sizes = _partitions(catalog, table)
    database = sizes.get("database") or ""
    target = f"{database}.{table}" if database and "." not in table else table
    real = real_table(catalog, "clickhouse", table)
    out = {"id": s["id"], "fingerprint": s.get("fingerprint"), "kind": s["kind"], "table": table, "database": database,
           "now": (s.get("outcome") or {}).get("words") or str((s.get("outcome") or {}).get("reason") or "not judged").replace("_", " "),
           "partition": pid, "neighbour": neighbour,
           "partition_rows": sizes.get("rows"), "estimate": _build_estimate(s, real, sizes.get("rows") or 0), "sql": [], "notes": []}
    if s["kind"] == "skip_index":
        name = ed.get("index")
        g = ed.get("granularity_chosen") or (ed.get("granularities") or [1])[0]
        add = f"ALTER TABLE {target} ADD INDEX {name} {ed.get('expr')} TYPE {ed.get('type')} GRANULARITY {g}"
        build = f"ALTER TABLE {target} MATERIALIZE INDEX {name} IN PARTITION ID '{pid}'"
        drop = f"ALTER TABLE {target} DROP INDEX {name}"
    else:
        name = ed.get("projection")
        body = re.search(r"ADD PROJECTION\s+\S+\s+(\(.*\))\s*$", (s.get("ddl") or [""])[0], re.S)
        add = f"ALTER TABLE {target} ADD PROJECTION {name} {body.group(1) if body else '(...)'}"
        build = f"ALTER TABLE {target} MATERIALIZE PROJECTION {name} IN PARTITION ID '{pid}'"
        drop = f"ALTER TABLE {target} DROP PROJECTION {name}"
        if ed.get("needs_setting"):
            out["notes"].append(f"the table needs {ed['needs_setting']} before the projection is added")
    if pid is None:
        out["notes"].append("the pulled catalog has no partitions for this table: choose a recent closed partition yourself")
        build = build.replace("'None'", "'<partition id>'")
    out["sql"] = [add, build]
    out["drop"] = drop
    # the normalized hashes of the statements production ran that it serves (`shape:<hash>`)
    out["hashes"] = [h for sv in s.get("serves") or [] if sv.get("sql_from") == "query_log"
                     for h in [str(sv.get("statement") or "").split(":", 1)[-1]] if h.isdigit()]
    out["name"] = name
    out["compare"] = (f"codecop db pull --locality-only --trial-compare {s['id']} (after the MATERIALIZE has finished and the statements "
                      "have run for a while): SelectedMarks per run, as a share of the marks each run chose from, on runs that read only "
                      f"partition {pid} after the build against before it (else against runs that read only {neighbour or 'a neighbour'}), "
                      "per statement it serves. A statement with no time bound reads every partition and is not compared. Counts only.")
    return out


def text(t: dict) -> str:
    """The trial as a .sql file a person reads and runs."""
    est = t["estimate"]
    cost = []
    if est.get("seconds") is not None:
        cost.append(f"about {human_duration(est['seconds'])}")
    if est.get("bytes_written") is not None:
        cost.append(f"about {human_bytes(est['bytes_written'])} written")
    if est.get("partition_bytes"):
        cost.append(f"the partition holds {human_bytes(est['partition_bytes'])}")
    lines = [f"-- codecop apply --trial {t['id']}: {t['kind'].replace('_', ' ')} on {t['table']}, proved on one partition.",
             "-- CodeCop runs none of this: review it, then run it yourself. Where it stands now: " + (t.get("now") or "not judged") + ".",
             "-- This trial (with its insert side within the limits on the sandbox) is what can make it Fixed.", "",
             "-- 1. Metadata only: no existing part is rewritten.", t["sql"][0] + ";", "",
             f"-- 2. Build it for one recent closed partition ({t['partition_rows'] or 0:,} rows"
             + (f"; {', '.join(cost)}, {est['basis']}" if cost else "; build cost not known: no sandbox build or no real size") + ").",
             "--    A mutation of that partition's parts; on a replicated table every replica builds it.", t["sql"][1] + ";", "",
             "-- 3. Let the statements it serves run on the trial partition, then compare (reads the query log, counts only):",
             f"--    {t['compare']}", "", "-- 4. No gain: remove it (metadata, and a light mutation).", "-- " + t["drop"] + ";"]
    for n in t["notes"]:
        lines.insert(4, f"-- Note: {n}.")
    return "\n".join(lines) + "\n"


def write(out_dir: Path, trials: list[dict]) -> list[Path]:
    base = out_dir / APPLY_DIR / TRIAL_DIR
    base.mkdir(parents=True, exist_ok=True)
    files = []
    for t in trials:
        p = base / f"{re.sub(r'[^A-Za-z0-9_-]', '_', t['id'])}.sql"
        p.write_text(text(t))
        files.append(p)
    import json
    (base / "trials.json").write_text(json.dumps(trials, indent=1, ensure_ascii=False))
    return files


def chosen(doc: dict, wanted: list[str]) -> list[dict]:
    """The suggestions to write a trial for: those named, else every skip index or projection counted on production
    with a gain (measured_on_production) and every one the sandbox verified."""
    want = {w.upper() for w in wanted or []}
    out = []
    for s in doc.get("table_suggestions") or []:
        if s["kind"] not in KINDS:
            continue
        if want:
            if s["id"].upper() in want or str(s.get("fingerprint") or "").upper() in want:
                out.append(s)
            continue
        if (s.get("outcome") or {}).get("reason") in ("measured_on_production", "verified"):
            out.append(s)
    return out
