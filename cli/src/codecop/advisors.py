"""The two access-path advisors behind one stage file, one bundle shape and one bench record.

advisor.json holds one document per engine, under `engines`: the ClickHouse access-path advisor's (advisor_ch.py: skip
indexes, projections, a re-key, FINAL rewrites) and the PostgreSQL index advisor's (advisor.py). Each advisor keeps its
own document (its tables, its runnable statements, its settings); what leaves it is one shape, `$defs.table_suggestion`
of run_bundle.schema.json, the same for both (`table_suggestions`). An advisor.json written before both advisors shared
the file (one engine's document at the top) is read as that engine's.
The SQLite and MongoDB advisors (advisor_sqlite.py, advisor_mongo.py) write the PostgreSQL advisor's document shape and
are proved and weighed by its bench (advisor_bench.py, advisor_worth.py).

Which statements are whose: a statement belongs to the advisor of the engine it was found for (the call site's
`engine`, the pull's engine). A call site with no engine belongs to an advisor only when the inventory names no other
engine at all: in a repository with both, it reaches neither. The engines an out dir is advised for are the engine of
its run (rank.json), else every engine the inventory has statements for (`codecop advise --engine` chooses).

bench.json keeps one `advisor` record: the run has one engine, so the record is that engine's advisor's (`engine`). While
the bench runs the record is also written to advisor_bench.json after each table, so what was measured survives a
sandbox that stops mid-run; a newer record there than bench.json's is the one read.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

FILE = "advisor.json"
PARTIAL_FILE = "advisor_bench.json"
SCHEMA_VERSION = 2
ENGINES = ("clickhouse", "postgres", "sqlite", "mongodb")


# ---- which statements are whose -----------------------------------------------------------------------------------

def named_engines(inventory: dict | None) -> set[str]:
    """Every engine some call site of the inventory names."""
    return {str(c.get("engine")) for c in (inventory or {}).get("call_sites") or [] if c.get("engine")}


def owns(statement_engine: str | None, engine: str, inventory: dict | None) -> bool:
    """Whether a statement found for `statement_engine` belongs to `engine`'s advisor. No engine: only when the
    inventory names no other engine."""
    if statement_engine:
        return statement_engine == engine
    return named_engines(inventory) <= {engine}


def statement_engines(inventory: dict | None) -> list[str]:
    """The advisors' engines the inventory has SELECT statements for, in ENGINES order."""
    found = set()
    for c in (inventory or {}).get("call_sites") or []:
        if c.get("is_test") or c.get("statement") != "select":
            continue
        for e in ENGINES:
            if owns(c.get("engine"), e, inventory):
                found.add(e)
    return [e for e in ENGINES if e in found]


def run_engines(inventory: dict | None, rank: dict | None, requested: str | None = None) -> list[str]:
    """The engines to advise for: the one asked for, else the run's (rank.json), else every engine with statements."""
    if requested:
        return [requested] if requested in ENGINES else []
    eng = (rank or {}).get("engine")
    if eng:
        return [eng] if eng in ENGINES else []
    return statement_engines(inventory)


# ---- the stage file -----------------------------------------------------------------------------------------------

def _engine_of(doc: dict) -> str | None:
    eng = doc.get("engine")
    if eng in ENGINES:
        return eng
    kinds = {s.get("engine") for s in doc.get("table_suggestions") or []}
    return next((e for e in ENGINES if e in kinds), None)


def wrap(doc: dict | None) -> dict | None:
    """advisor.json as {schema_version, engines: {engine: document}}, whatever version wrote it."""
    if not isinstance(doc, dict):
        return None
    if isinstance(doc.get("engines"), dict):
        return {**doc, "engines": {e: d for e, d in doc["engines"].items() if e in ENGINES and isinstance(d, dict)}}
    eng = _engine_of(doc)
    if eng is None:
        return None
    return {"schema_version": SCHEMA_VERSION, "engines": {eng: doc}}


def load(out_dir: Path) -> dict | None:
    path = Path(out_dir) / FILE
    if not path.exists():
        return None
    try:
        return wrap(json.loads(path.read_text()))
    except (OSError, ValueError):
        return None


def new() -> dict:
    return {"schema_version": SCHEMA_VERSION, "engines": {}}


def save(out_dir: Path, stage: dict) -> None:
    stage = {**stage, "schema_version": SCHEMA_VERSION, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    (Path(out_dir) / FILE).write_text(json.dumps(stage, indent=1, ensure_ascii=False, default=list))


def doc_of(stage: dict | None, engine: str) -> dict | None:
    return ((stage or {}).get("engines") or {}).get(engine)


def docs(stage: dict | None) -> list[tuple[str, dict]]:
    got = (stage or {}).get("engines") or {}
    return [(e, got[e]) for e in ENGINES if e in got]


# ---- the shared shape -----------------------------------------------------------------------------------------------

def shared(stage: dict | None, databases: set[str] | None = None) -> dict:
    """{table_suggestions, index_hygiene, advice}: every engine's suggestions in the one shape (no statement text, no
    rewritten statement, no parameter values), the hygiene evidence and each advisor's summary."""
    from . import advisor as pg, advisor_ch as ch
    out: dict = {"table_suggestions": [], "index_hygiene": [], "advice": {}}
    for eng, doc in docs(stage):
        if eng == "clickhouse":
            out["table_suggestions"] += ch.for_upload(doc) or []
            out["advice"][eng] = {"summary": doc.get("summary") or {}}
        else:
            if eng == "mongodb":
                from . import advisor_mongo
                up = advisor_mongo.for_upload(doc, databases) or {}
            else:
                up = pg.for_upload(doc, databases) or {}
            out["table_suggestions"] += up.get("table_suggestions") or []
            out["index_hygiene"] += up.get("index_hygiene") or []
            if up.get("advice"):
                out["advice"][eng] = up["advice"]
    return out


def table_advice(advice: dict) -> dict:
    """The bundle's `table_advice` section: per engine, the advisor's summary, basis and hand-offs."""
    return {"schema_version": SCHEMA_VERSION, "engines": advice}


def apply_record_of(engine: str):
    """The function that gives one advisor's document its bench record (the PostgreSQL advisor's, or its sibling's)."""
    from . import advisor_bench, advisor_mongo, advisor_sqlite
    return {"sqlite": advisor_sqlite.apply_record, "mongodb": advisor_mongo.apply_record}.get(engine, advisor_bench.apply_record)


# ---- the bench record ----------------------------------------------------------------------------------------------

def record_engine(record: dict | None) -> str | None:
    if not isinstance(record, dict):
        return None
    return record.get("engine") or ("clickhouse" if record.get("scales") is not None else None)


def write_partial(out_dir: Path, record: dict) -> None:
    """The bench record as it stands, written while the bench runs (each table): what survives a sandbox that stops."""
    try:
        (Path(out_dir) / PARTIAL_FILE).write_text(json.dumps({**record, "complete": False}, ensure_ascii=False, default=list))
    except OSError:
        pass


def clear_partial(out_dir: Path) -> None:
    try:
        (Path(out_dir) / PARTIAL_FILE).unlink()
    except OSError:
        pass


def latest_record(out_dir: Path, engine: str, bench: dict | None = None) -> dict | None:
    """The newest bench record of `engine`'s advisor: bench.json's, or one written by a bench that did not finish
    (advisor_bench.json, newer than bench.json's)."""
    if bench is None and (Path(out_dir) / "bench.json").exists():
        try:
            bench = json.loads((Path(out_dir) / "bench.json").read_text())
        except (OSError, ValueError):
            bench = None
    rec = (bench or {}).get("advisor")
    rec = rec if record_engine(rec) == engine else None
    path = Path(out_dir) / PARTIAL_FILE
    if path.exists():
        try:
            part = json.loads(path.read_text())
        except (OSError, ValueError):
            part = None
        if record_engine(part) == engine and str(part.get("started_at") or "") > str((rec or {}).get("started_at") or ""):
            return part
    return rec
