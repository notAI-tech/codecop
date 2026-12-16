"""Project synthetic child rows onto real parent keys, then check the rows SQLite actually kept."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path


def relation_ddl(sql: str) -> str:
    from .engines.base import QUOTED
    from .engines.sqlite import normalize_ddl
    # The shared DDL reader understands double-quoted names. Hide comments and string
    # defaults that contain the word REFERENCES before it looks for inline keys.
    return QUOTED.sub(lambda m: m[0] if m[0].startswith('"') else " ", normalize_ddl(sql))


def complete_keys(rank: dict, relations: list[dict]) -> None:
    """A declaration can name only part of a compound parent key. Complete it only
    when a real JOIN on these tables equates every part of the primary key."""
    from . import joins
    from .relations import table_columns
    pending = {}
    by_name = {d["name"]: d for d in rank["table_definitions"]}
    for r in relations:
        if r["same_as_parent"] or r["parent"] not in by_name:
            continue
        _, pk = table_columns(by_name[r["parent"]], "sqlite")
        if len(pk) > 1 and r["parent_column"].lower() in {n.lower() for n in pk}:
            pair = (r["table"].lower(), r["parent"].lower())
            pending.setdefault(pair, []).append((r, pk))
    if not pending:
        return
    book = joins.Book(None, engine="sqlite")
    for cand in rank.get("candidates") or []:
        sql = cand.get("baseline_sql") or ""
        if "join" not in sql.lower():
            continue
        try:
            facts = joins.analyze(sql, "sqlite", book)
        except (RecursionError, ValueError, AttributeError, TypeError, KeyError, IndexError):
            continue
        for f in facts:
            if f["sides"] != 2 or any(f[s]["kind"] != "table" or len(f[s]["tables"]) != 1 for s in ("driving", "joined")):
                continue
            for child, parent in [("driving", "joined"), ("joined", "driving")]:
                pair = (f[child]["tables"][0].lower(), f[parent]["tables"][0].lower())
                for rel, pk in pending.get(pair, ()):
                    keys = {k[parent].lower(): k[child] for k in f["keys"]}
                    if (rel["same_as_parent"] or len(keys) != len(f["keys"]) or set(keys) != {n.lower() for n in pk}
                            or keys[rel["parent_column"].lower()].lower() != rel["column"].lower()):
                        continue
                    rel["same_as_parent"] = [{"column": keys[n.lower()], "parent_column": n}
                                             for n in pk if n.lower() != rel["parent_column"].lower()]
                    rel["from_join"] = True
                    rel["basis"] += " and a join on the complete primary key"


def include_parents(full: dict, narrowed: dict, profile: dict) -> tuple[dict, dict]:
    """A follow-up that selects one query must retain the parent rows used to verify it."""
    from .relations import resolve
    related = resolve(full, profile)
    wanted = {t["name"] for t in narrowed["table_definitions"]}
    for name in reversed(related["order"]):
        if name in wanted:
            wanted.update(r["parent"] for r in related["relations"] if r["table"] == name)
    defs = [d for d in full["table_definitions"] if d["name"] in wanted]
    # The query that proved a relationship can be outside the follow-up selection.
    tables = []
    for t in profile["tables"]:
        links = list(t.get("relations") or [])
        for r in related["relations"]:
            if r["table"] == t["name"] and r.get("from_join"):
                links.append({"column": r["column"], "parent_table": r["parent"], "parent_column": r["parent_column"],
                              "same_as_parent": r["same_as_parent"], "basis": r["basis"]})
        tables.append({**t, "relations": links} if links else t)
    return {**narrowed, "table_definitions": defs}, {**profile, "tables": tables}


def link_fixtures(tables: list[dict], rank: dict, related: dict) -> list[dict]:
    """Propagate a requested child lookup to a single parent row before the parent loads.
    Work from leaves towards roots and leave the saved profile untouched."""
    from .rank import _columns
    by_name = {t["name"]: t for t in tables}
    defs = {d["name"]: d for d in rank["table_definitions"]}
    order = {t: i for i, t in enumerate(related["order"])}
    for r in sorted(related["relations"], key=lambda r: -order.get(r["table"], 0)):
        parent = r["parent"]
        if parent not in by_name or parent not in defs or r["table"] not in by_name:
            continue
        parsed = _columns(defs[parent].get("create_sql") or "", parent)
        if not parsed:
            continue
        cols = parsed[1]
        pairs = [(k["column"], k["parent_column"]) for k in [r, *r["same_as_parent"]]]
        fixtures = list(by_name[parent].get("fixtures") or [])
        seen = set()
        for f in fixtures:
            existing = {v.get("column"): v.get("value") for v in f.get("values") or []}
            seen.add(tuple(str(existing.get(col)) for _, col in pairs))
        for f in by_name[r["table"]].get("fixtures") or []:
            vals = {v["column"]: v.get("value") for v in f.get("values") or []}
            values = {p: vals.get(c) for c, p in pairs}
            signature = tuple(map(str, values.values()))
            if r.get("absent_value") == signature[0]:
                continue
            if signature in seen or any(p not in cols or v is None or str(v).upper() == "NULL" or
                    (re.search(r"\bINT(?:EGER)?\b", cols[p], re.I) and not re.fullmatch(r"-?\d{1,18}", str(v)))
                    for p, v in values.items()):
                continue
            seen.add(signature)
            fixtures.append({"id": f"__parent_{parent}_{len(fixtures)}", "min_rows": 1, "share": 0,
                             "values": [{"column": p, "value": v} for p, v in values.items()]})
        by_name[parent] = {**by_name[parent], "fixtures": fixtures}
    return list(by_name.values())


def prepare(sb, meta: dict, relations: list[dict]) -> list[dict]:
    """Keep one indexed key projection per relationship only while building its child.
    SQLite's CREATE TABLE AS assigns dense rowids in SELECT order even for sparse keys
    and WITHOUT ROWID parents. A composite key must stay together throughout."""
    from .datagen_sqlite import ident
    out = []
    for r in relations:
        pairs = [(r["column"], r["parent_column"])]
        pairs += [(s["column"], s["parent_column"]) for s in r["same_as_parent"]]
        parent = sb._name(r["parent"])
        pmeta = sb._meta.get(parent, {})
        item = {"column": r["column"], "relation": r, "total": 0}
        out.append(item)
        if any(c not in meta or meta[c]["generated"] or p not in pmeta for c, p in pairs):
            item["reason"] = "missing or generated key column"
            continue
        table = f"codecop_rel_{len(sb._maps)}"
        while table in sb._real:
            table += "_"
        sb._maps.append(table)
        keys = [f"k{i}" for i in range(len(pairs))]
        projection = ", ".join(f"p.{ident(p)} AS {k}" for k, (_, p) in zip(keys, pairs))
        required = " AND ".join(f"p.{ident(p)} IS NOT NULL" for c, p in pairs
                                if c == r["column"] or r.get("compound") or meta[c]["notnull"])
        order = ", ".join(keys)
        # A parent key can repeat in different tenants. Index the whole tuple,
        # with a second path to pick a parent within the current tenant.
        base = (f"SELECT DISTINCT {projection} FROM main.{sb._q(parent)} p WHERE {required} "
                f"ORDER BY {order} LIMIT {max(int(sb.max_relation_parents), 1)}")
        if len(keys) > 1:
            group = ", ".join(keys[1:])
            base = (f"SELECT *, row_number() OVER (PARTITION BY {group} ORDER BY k0) AS pos, "
                    f"count(*) OVER (PARTITION BY {group}) AS size FROM ({base}) ORDER BY {order}")
        sb._run(f"CREATE TEMP TABLE {table} AS {base}")
        sb._run(f"CREATE INDEX temp.{table}_keys ON {table} ({order})")
        if len(keys) > 1:
            sb._run(f"CREATE INDEX temp.{table}_group ON {table} ({group}, pos)")
        count = sb._run(f"SELECT count(*) FROM temp.{table}", fetch=True)[0][0]
        item.update(map=f"temp.{table}", total=count, pairs=[(c, k) for (c, _), k in zip(pairs, keys)],
                    unique=meta[r["column"]]["unique_alone"], skewed=r.get("distribution") == "skewed")
    return out


def _missing(key: str, rel: dict) -> str:
    from .datagen_sqlite import ident, quote
    if rel.get("compound"):
        parts = [key] + [f"c.{ident(p['column'])}" for p in rel["same_as_parent"]]
        return "(" + " OR ".join(f"{col} IS NULL" for col in parts) + ")"
    sentinel = rel.get("absent_value")
    if sentinel is None:
        return f"{key} IS NULL"
    return f"({key} IS NULL OR CAST({key} AS TEXT) = {quote(sentinel)})"


def project(exprs: list[str], names: list[str], relations: list[dict], profiles: dict) -> str:
    """Prefer exact fixture matches, then the same group, then a deterministic parent.
    Keep NULL optional links, and never join a generated child to more than one row."""
    from .datagen_sqlite import ident
    index = "_codecop_row"
    while index in {n.lower() for n in names}:
        index += "_"
    source = f"SELECT number AS {index}, {', '.join(exprs)} FROM codecop_n"
    for i, r in enumerate(relations):
        total, table = r["total"], r["map"]
        pairs = r["pairs"]
        fk = f"c.{ident(r['column'])}"
        match = " AND ".join(f"p.{k} IS c.{ident(c)}" for c, k in pairs)
        choices = [f"(SELECT p.rowid FROM {table} p WHERE {match} LIMIT 1)"]
        draw = f"codecop_hash(c.{index}, {4200+i})"
        if len(pairs) > 1:
            shared = " AND ".join(f"p.{k} IS c.{ident(c)}" for c, k in pairs[1:])
            size = f"(SELECT p.size FROM {table} p WHERE {shared} LIMIT 1)"
            choices += [f"(SELECT p.rowid FROM {table} p WHERE {shared} AND p.pos = 1 + {draw} % {size})",
                        f"(SELECT p.rowid FROM {table} p WHERE p.k0 IS {fk} LIMIT 1)"]
        if r["unique"]:
            draw = f"c.{index}"
        else:
            # Generated key labels need not match the parent's ID format.
            # Redrawing from every parent silently flattens a small, hot set.
            spec = profiles.get(r["column"], {}) if len(pairs) == 1 else {}
            if spec.get("kind") == "key" and spec.get("distinct"):
                total = min(total, max(1, int(spec["distinct"])))
            if r["skewed"] or spec.get("distribution") == "skewed":
                draw = f"codecop_skewed(c.{index}, {4200+i}, {total})"
        choices.append(f"1 + {draw} % {total}")
        missing = _missing(fk, r["relation"])
        values = {c: f"CASE WHEN {missing} THEN c.{ident(c)} ELSE m.{k} END" for c, k in pairs}
        columns = [f"{values.get(n, 'c.' + ident(n))} AS {ident(n)}" for n in names]
        source = (f"SELECT c.{index}, {', '.join(columns)} FROM ({source}) c "
                  f"JOIN {table} m ON m.rowid = coalesce({', '.join(choices)})")
    return f"SELECT {', '.join(ident(n) for n in names)} FROM ({source})"


def check(sb, name: str, prepared: dict) -> dict:
    """Check stored values after affinity conversion, counting each child exactly once."""
    from .datagen_sqlite import ident
    key = f"c.{ident(prepared['column'])}"
    table = prepared["map"]
    match = " AND ".join(f"p.{k} IS c.{ident(c)}" for c, k in prepared["pairs"])
    missing = f"NOT EXISTS(SELECT 1 FROM {table} p WHERE p.k0 IS {key})"
    broken = f"NOT EXISTS(SELECT 1 FROM {table} p WHERE {match})"
    absent = _missing(key, prepared["relation"])
    rows, orphans, failed = sb._run(
        f"SELECT count(*), total({missing}), total({broken}) FROM main.{sb._q(name)} c WHERE NOT {absent}",
        fetch=True)[0]
    return {**({"enforced": False, "reason": "no non-absent keys to check"} if not rows else {}),
            "checked": rows, "orphans": int(orphans), "mismatched": int(failed - orphans),
            "parents": prepared["total"], "conditional": "absent_value" in prepared["relation"]}


_ENGINES = {"sqlite": "SQLite", "postgres": "PostgreSQL", "clickhouse": "ClickHouse"}


@lru_cache(maxsize=12)
def _verified_links(path: Path, revision: tuple) -> tuple[str, ...]:
    """Cache small hints by artifact identity. Never retain the full bench for each scenario."""
    data = json.loads(path.read_bytes())
    engine = _ENGINES.get(data.get("engine"))
    if not engine or data.get("partial"):
        return ()
    tables = {t["name"]: t for scale in data["scales"] for t in scale["tables"]}
    lines = []
    for name, t in tables.items():
        if t.get("ok") is not True:
            continue
        for r in t.get("relations") or []:
            if not (r.get("enforced") is True and r.get("checked", 0) > 0
                    and r.get("orphans") == r.get("mismatched") == 0
                    and tables.get(r["parent"], {}).get("ok") is True):
                continue
            pairs = [r, *(r.get("same_as_parent") or [])]
            child = [s["column"] for s in pairs]
            parent = [s["parent_column"] for s in pairs]
            if all(re.fullmatch(r"[A-Za-z_]\w{0,62}(?:\.[A-Za-z_]\w{0,62})?", n)
                   for n in [name, r["parent"], *child, *parent]):
                note = " (optional)" if r.get("conditional") else ""
                lines.append(f"{engine} {name}({', '.join(child)}) -> {r['parent']}({', '.join(parent)}){note}")
    return tuple(lines)


def scenario_context(out_dir: Path) -> str:
    """Give scenario authors only verified synthetic join structure, never data or agent prose."""
    lines = []
    for directory in [out_dir, *(out_dir / e for e in _ENGINES)]:
        path = directory / "bench.json"
        try:
            if path.is_symlink() or directory.is_symlink() or not path.is_file():
                continue
            st = path.stat()
            if st.st_size <= 32 << 20:
                lines.extend(_verified_links(path, (st.st_mtime_ns, st.st_size, st.st_ino)))
        except (OSError, ValueError, KeyError, AttributeError, TypeError, RecursionError):
            continue
    intro = ("Synthetic relationships checked in a prior load. Confirm against current code and create "
             "your own related fixtures through the real API.")
    out = intro
    for line in dict.fromkeys(lines):
        if len(out) + len(line) < 1200:
            out += "\n" + line
    return out if out != intro else ""
