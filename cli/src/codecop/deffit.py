"""Whether a table definition fits the statements that use it: the columns they read or write, and the unique key an
`INSERT ... ON CONFLICT (cols)` names. A sibling repository's same-named table is used only when it fits as well as the
definition it would replace (this repository's own, else one inferred from the statements); the result says which."""

from __future__ import annotations

import re

INSERT_CONFLICT = re.compile(r"\bINSERT\s+INTO\s+([`\"\w.]+)[^;]*?\bON\s+CONFLICT\s*\(([^()]*)\)", re.I | re.S)


def _bare(name: str) -> str:
    return re.sub(r'[`"\[\]]', "", str(name or "")).split(".")[-1].lower()


_TARGETS: dict[tuple, dict] = {}


def conflict_targets(inventory: dict, engine: str, name: str) -> list[frozenset[str]]:
    """The ON CONFLICT column sets this repository's statements name for `name` (read once per call-site list)."""
    sites = (inventory or {}).get("call_sites") or []
    key = (id(sites), len(sites), engine)
    if key not in _TARGETS:
        _TARGETS.clear()
        by: dict[str, list] = {}
        for s in sites:
            if (s.get("engine") or "") != engine or s.get("is_test") or "CONFLICT" not in (s.get("sql") or "").upper():
                continue
            for m in INSERT_CONFLICT.finditer(s.get("sql") or ""):
                cols = frozenset(c.strip().strip('`"').lower() for c in m.group(2).split(",") if c.strip())
                if cols and cols not in by.setdefault(_bare(m.group(1)), []):
                    by[_bare(m.group(1))].append(cols)
        _TARGETS[key] = by
    return _TARGETS[key].get(_bare(name), [])


def _record(inventory: dict, name: str, repo: str | None) -> dict | None:
    return next((t for t in (inventory or {}).get("tables") or []
                 if _bare(t.get("name") or "") == _bare(name) and (t.get("from_repo") or None) == repo), None)


def unique_sets(d: dict, record: dict | None = None) -> list[frozenset[str]]:
    from .writes import PK_TABLE, UNIQUE_TABLE, _cols, _inline_keys
    text = d.get("create_sql") or ""
    out = [frozenset([c]) for c in _inline_keys(d)] + [frozenset([str(c).lower()]) for c in d.get("unique_columns") or []]
    for m in list(PK_TABLE.finditer(text)) + list(UNIQUE_TABLE.finditer(text)) + \
            list(re.finditer(r"CREATE\s+UNIQUE\s+INDEX[^;(]*\(([^;]*?)\)", text, re.I)):
        out.append(frozenset(_cols(m.group(1))))
    if record:         # the keys the repository declares (a definition written from them may build them plain)
        pk = [c.strip().strip('"`').lower() for c in re.split(r"\s*,\s*", record.get("primary_key") or "") if c.strip()]
        out += [frozenset(pk)] if pk else []
        out += [frozenset(c.lower() for c in ix["columns"]) for ix in record.get("indexes") or []
                if (ix.get("unique") or ix.get("primary")) and ix.get("columns")]
    return out


def misses(d: dict | None, inventory: dict, engine: str, name: str, record: dict | None = None) -> list[str]:
    """What the statements need that `d` lacks: columns, and unique keys for their ON CONFLICT targets."""
    if not d:
        return ["no definition"]
    from .definitions import _def_columns
    from .usageschema import _index
    got = _def_columns(d, engine)
    have = {c.strip('`"').lower() for c in (got[1] if got else {})}
    used = (_index(inventory, engine).get(_bare(name)) or {}).get("columns") or {} if engine in ("postgres", "clickhouse") else {}
    out = [f"column {c}" for c in sorted(used) if have and c.lower() not in have]
    keys = unique_sets(d, record)
    out += [f"unique key ({', '.join(sorted(t))}) for ON CONFLICT" for t in conflict_targets(inventory, engine, name) if t not in keys]
    return out


def with_conflict_keys(d: dict | None, inventory: dict, engine: str, name: str) -> dict | None:
    """An inferred PostgreSQL definition with a unique index for each ON CONFLICT target its statements name (production
    must have one, or the statement fails); the data load builds rows that keep it."""
    if not d or engine != "postgres" or not d.get("from_usage"):
        return d
    keys = unique_sets(d)
    adds = [t for t in conflict_targets(inventory, engine, name) if t not in keys]
    if not adds:
        return d
    q = ".".join('"' + p.replace('"', '""') + '"' for p in d["name"].split("."))
    extra = ";\n".join(f"CREATE UNIQUE INDEX ON {q} ({', '.join(chr(34) + c + chr(34) for c in sorted(t))})" for t in adds)
    return {**d, "create_sql": (d.get("create_sql") or "").rstrip().rstrip(";") + ";\n" + extra,
            "basis": (d.get("basis") or "").rstrip() + f" {len(adds)} unique key(s) from the ON CONFLICT targets its statements name."}


def choose(sibling: dict, sibling_repo: str, alternatives: list[tuple[str, dict | None]], inventory: dict, engine: str,
           name: str) -> dict:
    """The sibling's definition when it fits the statements as well as the best alternative (own, then inferred), else
    that alternative, labelled with why the sibling's was not used. Columns it lacks are added from usage afterwards
    (usageschema.complete), so only a missing unique key for an ON CONFLICT disqualifies it."""
    sm = [m for m in misses(sibling, inventory, engine, name, _record(inventory, name, sibling_repo)) if not m.startswith("column ")]
    if not sm:
        return sibling
    best, best_m, label = None, sm, ""
    for lab, d in alternatives:
        if d is None:
            continue
        m = [x for x in misses(d, inventory, engine, name, _record(inventory, name, None) if lab == "own" else None)
             if not x.startswith("column ")]
        if len(m) < len(best_m):
            best, best_m, label = d, m, lab
    if best is None:
        return {**sibling, "sibling_misses": sm[:6]}
    return {**best, "sibling_not_used": {"repo": sibling_repo, "misses": sm[:6], "used": label}}
