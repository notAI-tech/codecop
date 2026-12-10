"""MongoDB: an index tested for a read whose filter and sort no declared index serves.

The model is advisor_sqlite.py: one candidate per statement, proved with the PostgreSQL advisor's bench
(advisor_bench.run_table), worth (advisor_worth.py) and growth (advisor_growth.py), so a suggestion leaves in the shared
`table_suggestion` shape like any other. The statement is the command the code sends, as JSON (MONGODB.md 2.2).

  1. Candidates (`advise`, no database). From a `find` (filter, sort), an aggregate's leading `$match` and `$sort`, a
     count's or a distinct's query: the equality fields, then the sort fields with their directions, then one range
     field (equality, sort, range). `$in` is an equality when nothing is sorted, a range when a sort follows. A field
     asked with an operator no index serves (`$ne`, `$nin`, `$not`, `$exists`, an unanchored or case-insensitive
     `$regex`, `$size`, `$type`, `$all`, `$elemMatch`) stays a residual filter, out of the key; a statement with `$or`,
     `$nor`, `$expr`, `$where`, `$text` or a geo operator gets no candidate (`no_candidate` on its statement). A key
     with two array fields is refused (MongoDB cannot index parallel arrays); one of flags only is skipped
     (`skip_boolean_keys`, as on SQLite). One suggestion per distinct key per collection (`max_indexes_per_table`,
     most statements first). A plain index only: uniqueness is the application's decision.
  2. Declared indexes (trusted as existing: the indexes the code declares are read as built). One serves a statement
     when its leading fields are the statement's equality fields in any order, then its sort fields in order (every
     direction the same, or every one reversed); a partial index only when the filter implies its condition, a sparse
     one only when an equality names one of its fields. A served statement gets no candidate. In doubt, not served:
     the measurement can still reject a suggestion, while a wrong "served" hides the finding.
  3. Gate (`gate`, on the loaded collection, before the index is built): a statement it serves must, at baseline, scan
     the collection, sort in memory before a limit (without a limit the index examines the same documents), or examine
     at least `mongo_full_scan_share` of the collection's documents; and a read with no limit must return at most
     `mongo_max_returned_share` of the documents it examines (else no index can skip them). Otherwise the suggestion is
     dropped (`not_a_full_scan`).
  4. Proof: advisor_bench.run_table. Documents and index keys examined decide (bench.verdict), the same documents by
     the result hash; the collection's other statements are measured for regressions by the same counts. Time
     (`executionTimeMillis`, whole milliseconds) is shown and never decides: advisor.verdict_of skips its time rule here.
  5. Insert side (`write_cost`): the same documents inserted into two empty copies of the collection with its declared
     indexes, one with the new index too, in `insert_blocks` alternating blocks, `insert_rounds` times: time (each
     block's fastest round) and size on disk. writecost's limits and blockers.insert_cost_rule decide.
  6. Growth (`grow`/`shrink`, called by advisor_growth.run): the collection's documents copied in place with a new `_id`
     and one field of each unique index made distinct, marked `codecop_copy`; the copies deleted after.
  7. Size (`judge`): a Fixed suggestion on a collection whose size nobody measured is a "Possible fix"
     (not_judged / needs_production_fact), as on SQLite.

The fix is shown in the application's form: `<schema>.index({ field: 1, other: -1 })` in the model's file.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

from . import advisor as A
from .engines.base import QueryError

ENGINE = "mongodb"
FULL_SCAN_SHARE = 0.8       # [advisor] mongo_full_scan_share: the share of a collection's documents a scan examines
MAX_RETURNED_SHARE = 0.5    # [advisor] mongo_max_returned_share: an unlimited read returning more of what it examines has nothing to skip
RANGE = ("$gt", "$gte", "$lt", "$lte")
RESIDUAL = ("$ne", "$nin", "$not", "$exists", "$size", "$type", "$all", "$elemMatch", "$mod", "$bitsAllSet", "$bitsAnySet",
            "$bitsAllClear", "$bitsAnyClear", "$jsonSchema")
REFUSE = ("$or", "$nor", "$expr", "$where", "$text", "$near", "$nearSphere", "$geoWithin", "$geoIntersects", "$search")
NO_KEY = ("text", "2dsphere", "2d", "hashed", "geoHaystack")
MARK = re.compile(r"^«[^«»]*»$")
OPTIONAL = "«optional»"
COPY = "codecop_copy"
OFF_PATH = ("script", "tooling", "seed", "fixture", "test")     # call-site roles off the application's request and job paths


def _plain(v) -> bool:
    return v is None or isinstance(v, (bool, int, float)) or (isinstance(v, str) and not MARK.match(v))


def _direction(v) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)) and v in (1, -1):
        return int(v)
    if isinstance(v, str) and v.lower() in ("asc", "ascending", "desc", "descending"):
        return 1 if v.lower().startswith("asc") else -1
    return None


# ---- the command's filter and sort --------------------------------------------------------------------------------

def shape(cmd: dict) -> tuple[dict | None, dict, str]:
    """(filter, sort, why_not) of a read command: the part an index can serve."""
    if "find" in cmd:
        return cmd.get("filter") or {}, cmd.get("sort") or {}, ""
    if "aggregate" in cmd:
        pipe = cmd.get("pipeline") if isinstance(cmd.get("pipeline"), list) else []
        f, s = {}, {}
        for i, stage in enumerate(pipe[:2]):
            if not isinstance(stage, dict):
                break
            if "$match" in stage and i == 0:
                f = stage["$match"]
            elif "$sort" in stage and not s:
                s = stage["$sort"]
            else:
                break
        if not f and not s:
            return None, {}, "the pipeline does not start with $match or $sort"
        return f, s, ""
    if "count" in cmd or "distinct" in cmd:
        return cmd.get("query") or {}, {}, ""
    return None, {}, "not a read command"


def fields(filt) -> tuple[dict, str]:
    """{field: 'eq' | 'in' | 'range' | 'residual'} of a filter, and why it gets no index at all ('' when it may)."""
    out: dict[str, str] = {}
    rank = {"residual": 0, "range": 1, "in": 2, "eq": 3}

    def put(f: str, how: str) -> None:
        if rank[how] > rank.get(out.get(f, "residual"), -1) or f not in out:
            out[f] = how if f not in out or rank[how] > rank[out[f]] else out[f]

    def walk(x) -> str:
        if not isinstance(x, dict):
            return "the filter is not an object"
        for k, v in x.items():
            if k == OPTIONAL:
                continue
            if k == "$and":
                for part in v if isinstance(v, list) else []:
                    why = walk(part)
                    if why:
                        return why
                continue
            if k == "$comment":
                continue
            if k in REFUSE or k.startswith("$"):
                return f"no index serves this operator ({k})"
            if not isinstance(v, dict) or not any(str(o).startswith("$") for o in v):
                put(k, "eq")
                continue
            ops = {o for o in v if o != OPTIONAL}
            if ops & set(REFUSE):
                return f"no index serves this operator ({sorted(ops & set(REFUSE))[0]})"
            if "$eq" in ops:
                put(k, "eq")
            elif "$in" in ops:
                put(k, "in")
            elif ops & set(RANGE):
                put(k, "range")
            elif "$regex" in ops:
                rx, opt = v.get("$regex"), str(v.get("$options") or "")
                put(k, "range" if isinstance(rx, str) and rx.startswith("^") and "i" not in opt and not MARK.match(rx) else "residual")
            else:
                put(k, "residual")
        return ""
    why = walk(filt or {})
    return out, why


def _array_paths(table: dict | None) -> set[str]:
    """The paths through an array in the collection's schema (`tags[]` -> tags, `items[].sku` -> items and items.sku)."""
    out = set()
    for c in (table or {}).get("columns") or []:
        n = str(c.get("name") or "")
        if "[]" in n:
            head = n.split("[]")[0]
            out.add(head)
            out.add(n.replace("[]", ""))
    return out


def _types(table: dict | None) -> dict[str, str]:
    return {str(c.get("name") or "").replace("[]", ""): str(c.get("type") or "").lower() for c in (table or {}).get("columns") or []}


def field_order(cmd: dict | None) -> list[str]:
    """The filter's fields in the order the code writes them (the command's own keys are sorted, a filter's are not)."""
    out: list[str] = []

    def walk(x) -> None:
        if isinstance(x, dict):
            for k, v in x.items():
                if k in (OPTIONAL, "$and"):
                    walk(v)
                elif not k.startswith("$") and k not in out:
                    out.append(k)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    filt, _, _ = shape(cmd or {})
    walk(filt)
    return out


def limited(cmd: dict) -> bool:
    """The read stops after a number of documents (a limit, or a $limit stage after the leading $match / $sort)."""
    if "find" in cmd:
        return cmd.get("limit") not in (None, 0)
    return any(isinstance(st, dict) and "$limit" in st for st in (cmd.get("pipeline") or [])[:4]) if isinstance(cmd.get("pipeline"), list) else False


def as_index(key: list[tuple[str, int]]) -> dict:
    return {"columns": [f for f, _ in key], "desc": [f for f, d in key if d < 0]}


def key_of(cmd: dict, table: dict | None, cfg: dict, order_hint: list[str] | None = None) -> tuple[list[tuple[str, int]] | None, str]:
    """([(field, 1 | -1)], '') the index rule proposes for one read command, or (None, why not)."""
    filt, sort, why = shape(cmd)
    if filt is None:
        return None, why
    got, why = fields(filt)
    if why:
        return None, why
    if not isinstance(sort, dict):
        return None, "the sort is known only at run time"
    order = []
    for f, d in sort.items():
        dd = _direction(d)
        if dd is None or MARK.match(str(f)):
            return None, "a sort no index serves (a text score or a run-time sort)"
        order.append((f, dd))
    eq = [f for f, h in got.items() if h == "eq" or (h == "in" and not order)]
    hint = {f: i for i, f in enumerate(order_hint or [])}
    eq.sort(key=lambda f: hint.get(f, len(hint)))
    ranges = [f for f, h in got.items() if h == "range" or (h == "in" and order)]
    key = [(f, 1) for f in eq] + [(f, d) for f, d in order if f not in eq]
    rest = next((f for f in ranges if f not in {k for k, _ in key}), None)
    if rest:
        key.append((rest, 1))
    if not key:
        return None, ("no index serves these operators (" + ", ".join(sorted(f for f, h in got.items() if h == "residual")) + ")"
                      if got else "no filter and no sort")
    key = key[: int(cfg["max_key_columns"])]
    arrays = _array_paths(table)
    if sum(1 for f, _ in key if f in arrays or any(f.startswith(a + ".") for a in arrays)) > 1:
        return None, "two array fields: MongoDB does not index parallel arrays"
    types = _types(table)
    if cfg["skip_boolean_keys"] and all(types.get(f, "").startswith("bool") for f, _ in key):
        return None, "a key of flags only"
    if [f for f, _ in key] == ["_id"]:
        return None, "the _id index serves it"
    return key, ""


# ---- declared indexes ---------------------------------------------------------------------------------------------

def _implies(filt: dict, where) -> bool:
    """The filter implies a partial index's condition (each of its fields asked the same way). In doubt, False."""
    try:
        cond = json.loads(where) if isinstance(where, str) else where
    except ValueError:
        return False
    if not isinstance(cond, dict) or not isinstance(filt, dict):
        return False
    for f, c in cond.items():
        if f == "$and" and isinstance(c, list):
            if not all(_implies(filt, x) for x in c):
                return False
            continue
        if f.startswith("$"):
            return False
        v = filt.get(f)
        if v is None:
            return False
        eq = v.get("$eq") if isinstance(v, dict) and "$eq" in v else (None if isinstance(v, dict) else v)
        want = c.get("$eq") if isinstance(c, dict) and "$eq" in c else (None if isinstance(c, dict) else c)
        if not isinstance(c, dict) or "$eq" in c:
            if not (_plain(eq) and eq is not None and eq == want):
                return False
        elif c == {"$exists": True}:
            if not (eq is not None or (isinstance(v, dict) and set(v) & set(RANGE))):
                return False
        elif v != c:
            return False
    return True


def serves(ix: dict, key: list[tuple[str, int]], cmd: dict) -> bool:
    """A declared index ({columns, desc, where, method, sparse}) serves the statement the key was made for."""
    if (ix.get("method") or "") in NO_KEY or not ix.get("columns"):
        return False
    filt, sort, _ = shape(cmd)
    got, _ = fields(filt or {})
    order = [(f, _direction(d)) for f, d in (sort or {}).items()]
    cols = [str(c).replace("[]", "") for c in ix["columns"]]
    desc = {str(c).replace("[]", "") for c in ix.get("desc") or []}
    if ix.get("where") and not _implies(filt or {}, ix["where"]):
        return False
    eq = [f for f, h in got.items() if h == "eq" or (h == "in" and not order)]
    if ix.get("sparse") and not set(cols) & set(eq):
        return False
    if ix.get("unique") and set(cols) <= {f for f, h in got.items() if h == "eq"}:
        return True         # one document at most: nothing left to sort or narrow

    if len(cols) < len(eq) or set(cols[:len(eq)]) != set(eq):
        return False
    tail = [(f, d) for f, d in order if f not in eq]
    if tail:
        nxt = cols[len(eq):len(eq) + len(tail)]
        if nxt != [f for f, _ in tail]:
            return False
        same = {(-1 if c in desc else 1) * d for c, (_, d) in zip(nxt, tail)}
        if len(same) != 1:
            return False
    if not eq and not tail:
        return bool(key) and cols[0] == key[0][0]
    return True


# ---- candidates ---------------------------------------------------------------------------------------------------

def _index_name(table: str, key: list[tuple[str, int]]) -> str:
    base = re.sub(r"_+", "_", "codecop_" + re.sub(r"\W+", "_", table) + "_" + "_".join(re.sub(r"\W+", "_", f) + ("_d" if d < 0 else "")
                                                                                  for f, d in key)).lower()
    if len(base) > 60:
        base = base[:50] + "_" + hashlib.sha1(repr(key).encode()).hexdigest()[:8]
    return base


def _schema_var(root: Path | None, table: dict | None) -> tuple[str, str]:
    """(schema variable, file) of the collection's model, read at its model line; ('schema', file) when not found."""
    at = [str(x) for x in (table or {}).get("defined_at") or []]
    file = at[0].rsplit(":", 1)[0] if at else ""
    if root is None or not at:
        return "schema", file
    for loc in at:
        path, _, line = loc.rpartition(":")
        try:
            text = " ".join((Path(root) / path).read_text(errors="replace").splitlines()[int(line) - 1:int(line) + 1])
        except (OSError, ValueError, IndexError):
            continue
        m = re.search(r"\bmodel\s*(?:<[^>]*>)?\(\s*['\"`][^'\"`]+['\"`]\s*,\s*([A-Za-z_$][\w$]*)", text) or \
            re.search(r"\b([A-Za-z_$][\w$]*)\s*=\s*(?:new\s+(?:mongoose\.)?Schema\b|SchemaFactory\.createForClass\b)", text)
        if m:
            return m.group(1), path
    return "schema", file


def fix_text(schema_var: str, key: list[tuple[str, int]]) -> str:
    return f"{schema_var}.index({{ " + ", ".join(f"{f if re.match(r'^[A-Za-z_$][\w$]*$', f) else json.dumps(f)}: {d}" for f, d in key) + " })"


def advise(rank: dict | None, settings: dict | None = None, inventory: dict | None = None, root: Path | None = None) -> dict | None:
    """The document of advisor.json's `mongodb` entry over the run's MongoDB read commands; None when there are none."""
    if not rank or rank.get("engine") != ENGINE:
        return None
    cfg = A.settings_of(settings)
    tables = {A.short(t.get("name")): t for t in (inventory or {}).get("tables") or [] if t.get("name")}
    # a collection no schema defines: the definition the baseline assembled from its commands (baseline_mongo), labelled
    for d in rank.get("table_definitions") or []:
        if d.get("inferred_from") and d.get("name"):
            try:
                spec = json.loads(d.get("create_sql") or "")
            except ValueError:
                continue
            tables[A.short(d["name"])] = {"name": d["name"], "columns": spec.get("fields") or [], "indexes": spec.get("indexes") or [],
                                          "defined_at": d.get("defined_at") or [], "inferred_from": d["inferred_from"]}
    roles = {str(x.get("id")): str(x.get("role") or "") for x in (inventory or {}).get("call_sites") or []}
    keys: dict[str, list[dict]] = {}
    real: dict[str, str] = {}
    statements, refs = [], {}
    for c in rank.get("candidates") or []:
        if not c.get("baseline_sql") or not c.get("id") or c.get("sql_from") == "query_log" or isinstance(c.get("write"), dict):
            continue
        ref = f"site:{c['id']}"
        site = c.get("site") or {}
        names = list(c.get("tables") or [])
        statements.append({"ref": ref, "site_ids": [c["id"]], "tables": [A.short(t) for t in names], "finding": c.get("finding"),
                           "file": site.get("file"), "line": site.get("line"), "sql_from": c.get("sql_from"),
                           "role": roles.get(str(c["id"])) or "app"})
        for t in names:
            refs.setdefault(A.short(t), []).append(ref)
            real.setdefault(A.short(t), t)
        if len(names) != 1:
            continue
        try:
            cmd = json.loads(c["baseline_sql"])
        except ValueError:
            continue
        t = A.short(names[0])
        table = tables.get(t)
        if table is None:
            statements[-1]["no_candidate"] = "the collection has no schema in the repository"
            continue
        try:
            hint = field_order(json.loads(c.get("original_sql") or c["baseline_sql"]))
        except ValueError:
            hint = []
        key, why = key_of(cmd, table, cfg, hint)
        if key and any(serves(ix, key, cmd) for ix in table.get("indexes") or []):
            key, why = None, "a declared index serves it"
        if key is None:
            statements[-1]["no_candidate"] = why
            continue
        # a key proposed already that would serve this statement too (another order of its equality fields, its sort
        # walked the other way, a range after it) is the same index
        groups = keys.setdefault(t, [])
        group = next((g for g in groups if serves(as_index(g["key"]), key, cmd)), None)
        if group is None:
            group = {"key": key, "served": []}
            groups.append(group)
        group["served"].append({**statements[-1], "limited": limited(cmd)})
    if not statements:
        return None
    suggestions = []
    for t in sorted(keys):
        # the application's own reads first (a one-off script's after them), then the most statements
        ranked = sorted(keys[t], key=lambda g: (-sum(1 for x in g["served"] if x["role"] not in OFF_PATH), -len(g["served"]), g["key"]))
        ranked = ranked[: int(cfg["max_indexes_per_table"])]
        inferred = bool((tables.get(t) or {}).get("inferred_from"))
        var, file = _schema_var(root, tables.get(t)) if not inferred else ("", "")
        for group in ranked:
            key, served = list(group["key"]), group["served"]
            name = _index_name(real[t], key)
            ddl = json.dumps({"createIndexes": real[t], "indexes": [{"key": dict(key), "name": name}]})
            if inferred:        # no schema to add it to: the driver's form, where the code reaches the collection
                fix = {"text": fix_text(f"db.collection({json.dumps(real[t])})", key).replace(").index(", ").createIndex(", 1),
                       "file": served[0].get("file") or "", "indexes_from": "the indexes the code declares (read from the code); "
                       "the collection's fields assembled from the commands that use it"}
            else:
                fix = {"text": fix_text(var, key), "file": file, "indexes_from": "the indexes the code declares (read from the code)"}
            suggestions.append({
                "id": f"IX-{len(suggestions) + 1:03d}", "fingerprint": hashlib.sha1(f"{ENGINE}|index|{t}|{ddl}".encode()).hexdigest()[:12],
                "engine": ENGINE, "kind": "index", "table": real[t], "name": name, "ddl": [ddl], "source": "unserved_filter_or_sort",
                "key": {"columns": [{"column": f, "expression": False, "desc": d < 0} for f, d in key], "include": [], "where": "", "method": "btree"},
                "fix": fix, **({"inferred_table": True} if inferred else {}),
                "serves": [{"statement": x["ref"], "finding": x["finding"], "site_ids": x["site_ids"], "sql_from": x["sql_from"],
                            "file": x["file"], "line": x["line"], "weight": 1.0, "share": round(1 / len(refs.get(t) or [1]), 4),
                            "basis": "static", "limited": x["limited"]} for x in served],
                "basis": {"weights": "static"}})
    existing = {t: [{"name": ix.get("name"), "columns": [str(c).replace("[]", "") for c in ix.get("columns") or []],
                     "where": ix.get("where") or "", "method": ix.get("method") or "btree"}
                    for ix in (tables.get(t) or {}).get("indexes") or [] if ix.get("columns") and ix.get("columns") != ["_id"]]
                for t in refs}
    doc = {"schema_version": A.SCHEMA_VERSION, "engine": ENGINE, "settings": cfg,
           "basis": {"weights": "static", "statements_read": len(statements), "indexes_from": "the indexes the code declares"},
           "tables": [{"table": real[t], "statement_refs": refs[t], "statements": len(refs[t]), "weight": float(len(refs[t])),
                       "existing_indexes": existing.get(t) or [], "index_basis": ["declared in the code"]} for t in sorted(refs) if t in keys],
           "statements": statements, "table_suggestions": suggestions, "handoffs": [], "hygiene": []}
    doc["summary"] = A.summarize(doc)
    return doc


# ---- on the loaded sandbox ----------------------------------------------------------------------------------------

def gate(settings: dict | None):
    """The check run_table makes before building a suggestion: '' to build it, else why it is no suggestion."""
    share = float((settings or {}).get("mongo_full_scan_share") or FULL_SCAN_SHARE)
    returned = float((settings or {}).get("mongo_max_returned_share") or MAX_RETURNED_SHARE)
    rows: dict[str, int] = {}

    def check(sb, table: str, s: dict, served: dict) -> str:
        if table not in rows:
            try:
                rows[table] = int(sb.table_stats(sb._name(table)).get("rows") or 0)
            except QueryError:
                return "sandbox_could_not_run"
        n = rows[table]
        stops = {x.get("statement"): x.get("limited", True) for x in s.get("serves") or []}

        def wants(ref, m) -> bool:
            if not m.ok:
                return False
            if getattr(m, "blocking_sort", False) and stops.get(ref, True):
                return True         # a sort in memory before a limit (without one the index examines the same documents)
            scans = getattr(m, "collection_scan", False) or m.read_rows + getattr(m, "keys_examined", 0) >= share * n
            # a read that keeps most of what it examines and stops at no limit: no index can skip those documents
            return scans and (stops.get(ref, True) or m.result_rows <= returned * max(m.read_rows, 1))
        if not n or not any(wants(ref, m) for ref, m in served.items()):
            return "not_a_full_scan"
        return ""
    return check


DROPPED = ("not_a_full_scan",)


def plan_shape(sb, form: dict | None) -> str | None:
    """The winning plan of a runnable form, as text (advisor_bench.plan_shapes): an unchanged plan examines what it did,
    so its baseline stands for the run with the index."""
    if not form:
        return None
    m = sb.measure(form["sql"], form.get("params"), 1)
    return (m.explain or "").split("\n(documents examined")[0] if m.ok else None


def index_bytes(sb, table: str, name: str) -> int | None:
    try:
        return int((sb.table_stats(table).get("index_sizes") or {}).get(name) or 0) or None
    except QueryError:
        return None


def _scratch_indexes(sb, table: str) -> list[dict]:
    got = sb.command({"listIndexes": table}).get("cursor") or {}
    out = []
    for ix in got.get("firstBatch") or []:
        if ix.get("name") == "_id_":
            continue
        out.append({k: v for k, v in ix.items() if k not in ("v", "ns")})
    return out


def write_cost(sb, table: str, ddl: list[str], settings: dict | None) -> dict:
    """The insert side of one index: the same documents inserted into two empty copies of the collection (its declared
    indexes on both, the new one on one), in alternating blocks; time is each block's fastest round."""
    from .writecost import _median, near_limit, settings_of, within
    cfg = settings_of(settings)
    if not cfg["insert_cost"]:
        return {"measured": False, "reason": "insert_cost_off"}
    sides = {"base": f"codecop_wc_base_{table}", "var": f"codecop_wc_var_{table}"}
    try:
        n = min(int(sb.table_stats(table).get("rows") or 0), int(cfg["insert_rows"]))
        if n <= 0:
            return {"measured": False, "reason": "table_empty"}
        declared = _scratch_indexes(sb, table)
        new = [ix for text in ddl for ix in (json.loads(text).get("indexes") or [])]
        blocks = max(min(int(cfg["insert_blocks"]), n), 1)
        per = -(-n // blocks)
        rounds = max(int(cfg.get("insert_rounds") or 1), 1)
        best = {"base": [float("inf")] * blocks, "var": [float("inf")] * blocks}
        ratios = []
        big = sb.statement_timeout_s * 10
        for r in range(rounds):
            for side, coll in sides.items():
                sb.command({"drop": coll}) if _exists(sb, coll) else None
                sb.command({"create": coll})
                ix = declared + (new if side == "var" else [])
                if ix:
                    sb.command({"createIndexes": coll, "indexes": ix}, timeout=big)
            took = {"base": 0.0, "var": 0.0}
            for k in range(blocks):
                for side in (("base", "var") if (k + r) % 2 == 0 else ("var", "base")):
                    started = time.perf_counter()
                    sb.command({"aggregate": table, "cursor": {}, "pipeline": [
                        {"$sort": {"_id": 1}}, {"$skip": k * per}, {"$limit": per},
                        {"$merge": {"into": sides[side], "whenMatched": "fail", "whenNotMatched": "insert"}}]}, timeout=big)
                    ms = (time.perf_counter() - started) * 1000
                    took[side] += ms
                    best[side][k] = min(best[side][k], ms)
            if took["base"] > 0:
                ratios.append(round(took["var"] / took["base"], 3))
        sb.ask({"op": "checkpoint"}, timeout=big)       # before a checkpoint WiredTiger reports a few kB for a new collection
        size = {side: sb.table_stats(coll) for side, coll in sides.items()}
        on_disk = {side: int(s.get("bytes_on_disk") or 0) for side, s in size.items()}
        out = {"measured": True, "rows": n, "blocks": blocks, "rounds": rounds,
               "basis": "the same documents inserted into two empty copies of the collection with its declared indexes, one with the new index",
               "insert_time_ratio": round(sum(best["var"]) / sum(best["base"]), 3) if sum(best["base"]) else None,
               "insert_time_ratios": ratios, "insert_time_ratio_median_of_rounds": _median(ratios) if ratios else None,
               "storage_ratio": round(on_disk["var"] / on_disk["base"], 3) if on_disk["base"] else None,
               "thresholds": {"insert_cost_max_time_ratio": cfg["insert_cost_max_time_ratio"],
                              "insert_cost_max_storage_ratio": cfg["insert_cost_max_storage_ratio"]}}
        out["within"] = within(out, cfg)
        out["near_limit"] = near_limit(out, cfg)
        return out
    except (QueryError, ValueError) as e:
        return {"measured": False, "reason": "server_error", "error": str(e)[:300]}
    finally:
        for coll in sides.values():
            try:
                sb.command({"drop": coll})
            except QueryError:
                pass


def _exists(sb, coll: str) -> bool:
    got = sb.command({"listCollections": 1, "filter": {"name": coll}, "nameOnly": True})
    return bool((got.get("cursor") or {}).get("firstBatch"))


def grow(sb, table: str, factor: int, max_rows: int) -> dict:
    """The collection grown in place (advisor_growth.grow's contract): {grown: True, rows, factor} or {grown: False, why}."""
    try:
        n = int(sb.table_stats(table).get("rows") or 0)
        if n <= 0:
            return {"grown": False, "why": "empty_table"}
        copies = min(int(factor), max(int(max_rows) // n, 1)) - 1
        if copies < 1:
            return {"grown": False, "why": "at_growth_max_rows"}
        distinct: dict[str, dict] = {}
        for ix in _scratch_indexes(sb, table):
            if not ix.get("unique"):
                continue
            first = next(iter(ix.get("key") or {}), None)
            if first and first not in distinct:
                top = (sb.command({"aggregate": table, "cursor": {}, "pipeline": [
                    {"$group": {"_id": None, "m": {"$max": {"$abs": {"$cond": [{"$isNumber": f"${first}"}, f"${first}", 0]}}}}}]})
                    .get("cursor") or {}).get("firstBatch") or [{}]
                span = int(float((top[0] or {}).get("m") or 0)) + 1
                distinct[first] = {"span": span}
        big = sb.statement_timeout_s * 10
        for k in range(1, copies + 1):
            changed = {f: {"$switch": {"branches": [
                {"case": {"$eq": [{"$type": f"${f}"}, "string"]}, "then": {"$concat": [f"${f}", f"~g{k}"]}},
                {"case": {"$isNumber": f"${f}"}, "then": {"$add": [f"${f}", k * d["span"]]}}], "default": f"${f}"}}
                for f, d in distinct.items()}
            sb.command({"aggregate": table, "cursor": {}, "pipeline": [
                {"$match": {COPY: {"$exists": False}}}, {"$unset": "_id"}, *([{"$set": changed}] if changed else []), {"$set": {COPY: k}},
                {"$merge": {"into": table, "whenMatched": "fail", "whenNotMatched": "insert"}}]}, timeout=big)
        after = int(sb.table_stats(table).get("rows") or 0)
    except QueryError as e:
        shrink(sb, table, {"grown": True})
        return {"grown": False, "why": "copy_failed", "error": str(e).splitlines()[0][:200]}
    return {"grown": True, "rows": [n, after], "factor": copies + 1}


def shrink(sb, table: str, state: dict) -> None:
    if not state.get("grown"):
        return
    try:
        sb.command({"delete": table, "deletes": [{"q": {COPY: {"$exists": True}}, "limit": 0}]}, timeout=sb.statement_timeout_s * 10)
    except QueryError:
        pass


# ---- the verdicts and the shared shape ----------------------------------------------------------------------------

def examined(m: dict | None) -> int:
    return int((m or {}).get("read_rows") or 0) + int((m or {}).get("keys_examined") or 0)


def apply_record(doc: dict, record: dict | None, insert_settings: dict | None = None, worth_inputs: dict | None = None) -> dict:
    """advisor_bench.apply_record for this advisor: a suggestion the gate dropped is removed, the rest judged as the
    PostgreSQL advisor's are, read gain in documents and index keys examined, then `judge`."""
    from . import advisor_bench
    dropped = set()
    for sc in (record or {}).get("scales") or []:
        dropped |= {r.get("fingerprint") for r in sc.get("results") or [] if r.get("skip") in DROPPED}
    if dropped:
        doc["table_suggestions"] = [s for s in doc.get("table_suggestions") or [] if s.get("fingerprint") not in dropped]
        doc["dropped"] = sorted(x for x in dropped if x)
    advisor_bench.apply_record(doc, record, insert_settings, worth_inputs)
    for s in doc.get("table_suggestions") or []:
        rows = [x for x in s.get("serves") or [] if x.get("role") == "measured" and (x.get("before") or {}).get("ok") and (x.get("after") or {}).get("ok")]
        rows = [x for x in rows if (x.get("honest_verdict") or x.get("verdict")) == "win"] or rows      # what the statements it won examine
        if rows:
            b, a = sum(examined(x["before"]) for x in rows), sum(examined(x["after"]) for x in rows)
            rg = {k: v for k, v in (s.get("read_gain") or {}).items() if k not in ("pages_before", "pages_after")}
            s["read_gain"] = {**rg, "examined_before": b, "examined_after": a, "ratio": round(a / b, 4) if b else None,
                              "unit": "documents and index keys examined"}
    judge(doc, worth_inputs)
    return doc


def judge(doc: dict, worth_inputs: dict | None) -> None:
    """Fixed on a collection whose size nobody measured: not_judged / needs_production_fact, a "Possible fix"."""
    plausible = (worth_inputs or {}).get("plausible") or {}
    measured = (worth_inputs or {}).get("measured_rows") or {}
    for s in doc.get("table_suggestions") or []:
        v = s.get("verdict") or {}
        t = A.short(s.get("table"))
        if v.get("state") != "fixed" or ((plausible.get(t) or (0, ""))[1] == "real catalog" and not s.get("inferred_table")):
            continue
        ev = dict(v.get("evidence") or {})
        rg = s.get("read_gain") or {}
        grows = ev.get("grows") if isinstance(ev.get("grows"), dict) else {}
        head = grows.get("words") if grows.get("fix") else \
            (f"examines {rg.get('examined_before')} -> {rg.get('examined_after')} documents and index keys, same documents"
             + (f", at {measured[t]:,} documents" if measured.get(t) else ""))
        # a collection no schema defines: its fields assembled from the commands, so at most a "Possible fix" at any size
        extra = "; the collection's definition is assembled from the commands that use it" if s.get("inferred_table") else ""
        ev.update(verified=True, assumed=True, was="verified",
                  possible={"words": f"{head}{extra}; how many documents the collection holds in production is not known"})
        s["verdict"] = {"state": "not_judged", "reason": "needs_production_fact", "from": "sandbox", "evidence": ev}
    doc["summary"] = A.summarize(doc)


def for_upload(doc: dict, databases: set[str] | None = None) -> dict | None:
    """advisor.for_upload, with the command kept as the DDL (an index key holds field names and directions, no value)
    and the counts named as they are: documents and index keys examined."""
    up = A.for_upload(doc, databases)
    if not up:
        return up
    mine = {s["id"]: s for s in doc.get("table_suggestions") or []}
    for out in up.get("table_suggestions") or []:
        s = mine.get(out["id"]) or {}
        out["ddl"] = list(s.get("ddl") or [])
        ed = out.setdefault("engine_detail", {})
        for k in ("pages_before", "pages_after"):
            ed.pop(k, None)
        rg = s.get("read_gain") or {}
        ed.update({k: rg[k] for k in ("examined_before", "examined_after", "unit") if rg.get(k) is not None})
        if s.get("fix"):
            ed["fix"] = dict(s["fix"])
        rows = {x.get("statement"): x for x in s.get("serves") or []}
        for sv in out.get("serves") or []:
            x, typ = rows.get(sv.get("statement")) or {}, (sv.get("measured") or {}).get("typical")
            if typ:
                typ.pop("before_pages", None)
                typ.pop("after_pages", None)
                typ.update(before_keys=int((x.get("before") or {}).get("keys_examined") or 0),
                           after_keys=int((x.get("after") or {}).get("keys_examined") or 0))
        out["read_gain"]["read_ratio_typical"] = rg.get("ratio")
    return up
