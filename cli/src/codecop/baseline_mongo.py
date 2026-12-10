"""The baseline pass for MongoDB: every read command the code sends becomes a bench candidate, with no agent.

baseline.py builds its candidates from SQL text (driver placeholders, typed parameters, the plan gate, DDL). A MongoDB
call site carries the command as JSON (MONGODB.md 2.2: `sql` holds `{"find": .., "filter": .., ...}` with sorted
keys), so this module does the same job on the command: one candidate per distinct command (`B-<sql_hash>`), its
collection's definition from the inventory table (fields and declared indexes), and a profile from the fields alone
(datagen_mongo.schema_profile). The bench measures them like any candidate (bench.run, engines/mongodb.py).

Run-time values: "«name»" in a value position of a filter is bound in the sandbox from a drawn document
(mongo_harness.js). A part added under a condition (the key "«optional»") is left out: the command is measured as
sent with none of its optional parts, and the candidate says so. A `skip` or `limit` known only at run time takes the
pass's `limit_value` / `offset_value`. Anything else known only at run time (a whole filter, a field name, a sort, a
pipeline stage) leaves the command out with the reason `run_time_parts_in_text`.

A collection no schema defines (reached only through the plain driver), or one known only from the indexes the driver
creates on it, is assembled from every command of the run that uses it (schema_mongoose.inferred_table: the fields its
filters, sorts, updates and inserts name) when `[baseline] usage_definitions` is on, as usageschema.py does for SQL
tables. The definition is labelled (`inferred`, `from_usage`, `inferred_from`) and the statement lists it under
`inferred_tables`: never the repository's own definition.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections import Counter

MARK = re.compile(r"^«([^«»]*)»$")
OPTIONAL = "«optional»"
READS = ("find", "aggregate", "distinct", "count")


def _bare(name: str) -> str:
    return re.sub(r"[`\"\[\]]", "", name or "").split(".")[-1].lower()


def _strip_optional(x, notes: list[str]):
    if isinstance(x, dict):
        out = {}
        for k, v in x.items():
            if k == OPTIONAL:
                notes.append("measured with none of the parts the code adds under a condition")
                continue
            kept = _strip_optional(v, notes)
            if kept == {} and isinstance(v, dict) and v:
                continue        # a field asked only under a condition: left out, not compared with {}
            out[k] = kept
        return out
    if isinstance(x, list):
        return [_strip_optional(v, notes) for v in x]
    return x


def _unbindable(x, in_value: bool = False) -> str:
    """Why a run-time part can not be bound ("" when every one sits in a value position of a filter)."""
    if isinstance(x, str):
        return "" if in_value or not MARK.match(x) else f"run-time part {x}"
    if isinstance(x, dict):
        for k, v in x.items():
            if "«" in k:
                return f"a field name known only at run time ({k})"
            why = _unbindable(v, in_value)
            if why:
                return why
        return ""
    if isinstance(x, list):
        return next((w for w in (_unbindable(v, in_value) for v in x) if w), "")
    return ""


def runnable(cmd: dict, cfg: dict) -> tuple[dict | None, list[str], str]:
    """(command, notes, why_not): the command as the sandbox runs it, or None and the reason."""
    notes: list[str] = []
    cmd = _strip_optional(copy.deepcopy(cmd), notes)
    for key, default in (("limit", cfg.get("limit_value", 100)), ("skip", cfg.get("offset_value", 0))):
        if isinstance(cmd.get(key), str) and MARK.match(cmd[key]):
            cmd[key] = int(default)
            notes.append(f"`{key}` known only at run time: measured with {default}")
    filters = []
    if "find" in cmd:
        filters.append(("filter", cmd.get("filter")))
    if "distinct" in cmd:
        filters.append(("query", cmd.get("query")))
    if "aggregate" in cmd:
        pipe = cmd.get("pipeline")
        if not isinstance(pipe, list):
            return None, notes, "the pipeline is known only at run time"
        for i, stage in enumerate(pipe):
            if isinstance(stage, dict) and "$match" in stage:
                filters.append((f"pipeline[{i}].$match", stage["$match"]))
    for where, f in filters:
        if isinstance(f, str):
            return None, notes, f"the {where} is known only at run time"
        if isinstance(f, dict) and any("«" in k for k in _keys(f)):
            return None, notes, f"a field name in the {where} is known only at run time"
    rest = {k: v for k, v in cmd.items() if k not in ("filter", "query")}
    if "aggregate" in rest:
        rest["pipeline"] = [{k: v for k, v in s.items() if k != "$match"} if isinstance(s, dict) else s for s in rest["pipeline"]]
    why = _unbindable(rest)
    if why:
        return None, notes, why
    return cmd, notes, ""


def _keys(x):
    if isinstance(x, dict):
        for k, v in x.items():
            yield k
            yield from _keys(v)
    elif isinstance(x, list):
        for v in x:
            yield from _keys(v)


def equalities(cmd: dict) -> dict[str, list]:
    """field -> the literal values a filter of the command compares it with by equality ([] for a run-time value)."""
    out: dict[str, list] = {}

    def walk(f, prefix: str = "") -> None:
        if not isinstance(f, dict):
            return
        for k, v in f.items():
            if k in ("$and", "$or") and isinstance(v, list):
                for x in v:
                    walk(x, prefix)
            elif k == OPTIONAL:
                walk(v, prefix)
            elif not k.startswith("$"):
                if isinstance(v, dict) and set(v) & {"$eq", "$in"}:
                    vals = v.get("$in") if isinstance(v.get("$in"), list) else [v.get("$eq")]
                elif isinstance(v, (str, int, float)) and not isinstance(v, bool):
                    vals = [v]
                else:
                    continue
                out.setdefault(prefix + k, []).extend(x for x in vals if not (isinstance(x, str) and MARK.match(x)))
    walk(cmd.get("filter") or cmd.get("query"))
    for stage in cmd.get("pipeline") or [] if isinstance(cmd.get("pipeline"), list) else []:
        if isinstance(stage, dict):
            walk(stage.get("$match"))
    return out


def definition(table: dict) -> dict:
    """An inventory table (fields and declared indexes) as the MongoDB sandbox's definition."""
    spec = {"create": table["name"], "fields": [{k: v for k, v in c.items() if k in ("name", "type", "enum", "ref", "maxlength")}
                                                for c in table.get("columns") or []],
            "indexes": [{k: v for k, v in ix.items() if k in ("name", "columns", "unique", "where", "desc", "method", "sparse", "ttl_seconds")}
                        for ix in table.get("indexes") or []]}
    return {"name": table["name"], "create_sql": json.dumps(spec, sort_keys=True), "source": "repository",
            "defined_at": list(table.get("defined_at") or [])}


def inferred_definitions(inventory: dict) -> dict[str, dict]:
    """bare collection name -> a table assembled from the run's commands, for every collection the inventory has no
    schema of (or only the driver's indexes): schema_mongoose.inferred_table over its non-test sites."""
    from .baseline import _is_test
    from .discover.schema_mongoose import inferred_table
    tables = {_bare(t["name"]): t for t in inventory.get("tables") or [] if t.get("name")}
    cmds: dict[str, tuple[str, list[dict]]] = {}
    for s in inventory.get("call_sites") or []:
        if (s.get("engine") or "") != "mongodb" or _is_test(s) or not s.get("parse_ok"):
            continue
        try:
            cmd = json.loads(s.get("sql") or "")
        except ValueError:
            continue
        for name in s.get("tables") or []:
            if not isinstance(name, str) or MARK.match(name):
                continue
            t = tables.get(_bare(name))
            if t is None or t.get("schema_source") == "code_indexes":
                cmds.setdefault(_bare(name), (name, []))[1].append(cmd)
    out = {}
    for key, (name, got) in cmds.items():
        base = tables.get(key)
        t = inferred_table(base["name"] if base else name, got, base)
        t["from_usage"] = base is None
        out[key] = t
    return out


def inferred_definition(table: dict) -> dict:
    n, cols = table["inferred_from"], len(table["columns"])
    head = "the repository has no schema of it" if table.get("from_usage") else \
        f"the repository declares only its indexes; {table.get('usage_columns', 0)} field(s) added"
    return {**definition(table), "inferred": True, "from_usage": bool(table.get("from_usage")), "schema_only": True,
            "inferred_from": n,
            "basis": (f"Assembled by CodeCop from the {n} command(s) that use it: {head}. {cols} fields, typed from the values "
                      "they are compared with or set to, else from their names, else String. Indexes: only _id and any "
                      "the code declares.")}


def relations_of(table: dict, by_name: dict[str, dict]) -> list[dict]:
    """A field with `ref` (a model or collection name) points at the `_id` of that collection's documents."""
    out = []
    for c in table.get("columns") or []:
        ref = c.get("ref")
        parent = by_name.get(_bare(str(ref or ""))) or next((t for t in by_name.values() if _bare(t.get("model") or "") == _bare(str(ref or ""))), None)
        if ref and parent:
            out.append({"table": table["name"], "column": c["name"], "parent": parent["name"], "parent_column": "_id",
                        "same_as_parent": [], "source": "schema", "basis": f"the schema's ref to {ref}"})
    return out


def extend(rank: dict | None, profile: dict | None, inventory: dict, cfg: dict) -> tuple[dict | None, dict | None, dict]:
    """Like baseline.extend, for engine `mongodb`: (rank, profile, doc), copies; the files on disk are not changed."""
    from . import datagen_mongo, loopschema
    from .baseline import SCHEMA_VERSION, _is_test, _role, label, statement_title
    engine = "mongodb"
    doc = {"schema_version": SCHEMA_VERSION, "engine": engine, "settings": cfg, "statements": [], "skipped": {}, "by_reason": {},
           "tables": {"catalog": 0, "repository": 0, "sibling": 0, "agent": 0}}
    rank = copy.deepcopy(rank) if rank else {"engine": engine, "engine_version": "", "candidates": [], "table_definitions": [],
                                              "agent": {"runner": "", "model": "", "cost_usd": 0.0}, "shortlist": [], "rejected": []}
    profile = copy.deepcopy(profile) if profile else {"engine": engine, "tables": []}
    tables = {_bare(t["name"]): t for t in inventory.get("tables") or [] if t.get("name")}
    inferred = inferred_definitions(inventory) if cfg.get("usage_definitions", True) is not False else {}
    known = {**tables, **inferred}
    covered ={str(c.get("id")) for c in rank.get("candidates") or [] if c.get("baseline_sql")}
    groups: dict[str, dict] = {}
    for s in inventory.get("call_sites") or []:
        if (s.get("engine") or "") != engine or s.get("statement") != "select" or _is_test(s) or _role(s) == "migration":
            continue
        sid = str(s.get("id") or "")
        if not (s.get("sql") or "").strip():
            doc["skipped"][sid] = "no_statement_text"
            continue
        if not s.get("parse_ok"):
            doc["skipped"][sid] = "does_not_parse"
            continue
        h = s.get("sql_hash") or hashlib.sha1(s["sql"].encode()).hexdigest()[:16]
        g = groups.setdefault(h, {"sql_hash": h, "site": s, "site_ids": []})
        g["site_ids"].append(sid)
    added: dict[str, dict] = {}
    out = []
    schema_rows = int(loopschema.DEFAULTS["schema_rows"])
    for g in sorted(groups.values(), key=lambda g: (-len(g["site_ids"]), g["sql_hash"])):
        site, h = g["site"], g["sql_hash"]
        entry = {"finding": label(h), "sql_hash": h, "site_ids": g["site_ids"], "site": {"file": site.get("file"), "line": site.get("line")}}
        doc["statements"].append(entry)
        if any(i in covered for i in g["site_ids"]):
            entry.update(state="covered", reason="covered_by_agent")
            continue
        if cfg.get("max_statements") and len(out) >= int(cfg["max_statements"]):
            entry.update(state="not_measured", reason="over_max_statements")
            continue
        try:
            cmd = json.loads(site["sql"])
        except ValueError as e:
            entry.update(state="not_measured", reason="does_not_parse", detail=str(e)[:200])
            continue
        op = next((k for k in READS if k in cmd), None)
        name = str(cmd.get(op) or "") if op else ""
        if not op or not name or MARK.match(name):
            entry.update(state="not_measured", reason="run_time_parts_in_text" if MARK.match(name) else "no_statement_text",
                         detail="the collection is known only at run time" if MARK.match(name) else "not a read command")
            continue
        t = known.get(_bare(name))
        if t is None:
            entry.update(state="does_not_plan", reason="table_not_pulled", tables=[name],
                         detail=f"no schema of {name} in the repository")
            continue
        sent, notes, why = runnable(cmd, cfg)
        if sent is None:
            entry.update(state="not_measured", reason="run_time_parts_in_text", detail=why[:300])
            continue
        d = added.get(t["name"]) or (inferred_definition(t) if t.get("inferred_from") else definition(t))
        added[t["name"]] = d
        if d.get("from_usage"):
            # assembled from usage: still no schema anywhere, so it stays on the project's list of tables to find
            entry["inferred_tables"] = [t["name"]]
        cand = {"finding": entry["finding"], "id": str(site.get("id")), "title": statement_title("select", [t["name"]], site), "severity": "low",
                # the reader's key order kept: a sort's (and an index key's) order is its meaning
                "confidence": "high", "baseline_sql": json.dumps(sent), "original_sql": site["sql"], "params": {},
                "param_ops": {}, "tables": [t["name"]], "variants": [], "causes": [], "sql_from": "code", "baseline_pass": True,
                "same_sql_sites": len(g["site_ids"]), "site": {"file": site.get("file"), "line": site.get("line")},
                "assumptions": notes + ["a baseline of the code's own command; run-time values bound from a document drawn in the "
                                        "sandbox (no agent)"]}
        out.append(cand)
        entry.update(state="candidate", tables=cand["tables"])
    doc["by_reason"] = dict(Counter(e.get("reason") for e in doc["statements"] if e.get("state") != "candidate")
                            + Counter(doc["skipped"].values()))
    if not out:
        return rank, profile, doc
    have = {_bare(d["name"]) for d in rank.get("table_definitions") or []}
    rank["table_definitions"] = list(rank.get("table_definitions") or []) + [d for n, d in sorted(added.items()) if _bare(n) not in have]
    by_table = {_bare(t["name"]) for t in profile.get("tables") or []}
    for n, d in sorted(added.items()):
        if _bare(n) in by_table:
            doc["tables"]["agent"] += 1
            continue
        equal: dict[str, list] = {}
        for c in out:
            if c["tables"] == [n]:
                for k, v in equalities(json.loads(c["baseline_sql"])).items():
                    equal.setdefault(k, []).extend(x for x in v if x not in equal.get(k, []))
        prof = datagen_mongo.schema_profile(d, schema_rows, f"schema only: {schema_rows:,} documents (setting schema_rows)", equal,
                                            int(loopschema.DEFAULTS["key_rows_per_value"]))
        prof["relations"] = [r for r in relations_of(known[_bare(n)], tables) if _bare(r["parent"]) in {_bare(x) for x in added}]
        profile.setdefault("tables", []).append(prof)
        doc["tables"]["repository"] += 1
    rank["candidates"] = list(rank.get("candidates") or []) + out
    return rank, profile, doc
