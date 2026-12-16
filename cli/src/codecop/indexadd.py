"""Indexes to add: a verified index that makes reads faster and costs writes and storage.

Fixed holds free wins only: a change with the same output that reads less and costs nothing else (a rewrite). An added
index (a PostgreSQL, SQLite, MySQL or MongoDB index; a ClickHouse skip index or projection) is a normal suggestion of its
own whose price is write time and storage, so it is listed apart ("Indexes to add"), never called a fix or a win, and
never a trade-off ("Faster here, slower elsewhere") for its insert cost alone:

  promote     a verified index whose only cost was its insert side (`fix_costs_inserts`, `insert_cost_near_limit`, the
              trigram or expression index of shapes/) is judged like a fix (worth.py, advisor_worth.py: low value, already
              indexed, the same index as another), its old reason kept as `evidence.was`.
  mark        one that stays Fixed carries `evidence.index_suggestion`: read latency before -> after at the largest scale
              and its speed-up, the measured insert-time ratio and storage ratio (index bytes), a warning over
              `[blockers] index_insert_warn_ratio` (default 3: shown, never moved out), and the existing index that already
              leads with the most of its key columns (`near_index`). An index whose read time does not drop to at most
              `negligible_kept_share` of the statement's (fewer rows or bytes alone) is a low value fix (`negligible_gain`,
              why `time_not_saved`).

fixgroups.proof_state reads the marker ("index"); older findings.json without it read as before. A statement finding
counts in Fixed when any variant without an index won (the free fix is the fix).
"""

from __future__ import annotations

import re

INSERT_SIDE = ("fix_costs_inserts", "insert_cost_near_limit", "dbshape.trigram_costs_inserts", "dbshape.fulltext_costs_inserts")
INDEX_KINDS = {"index", "btree_index", "covering_index", "partial_index", "expression_index", "skip_index", "projection"}
ADDS = re.compile(r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\b|\bADD\s+(?:INDEX|PROJECTION)\b|\bcreateIndex\b", re.I)
MARK = "index_suggestion"
WARN_RATIO = 3.0        # [blockers] index_insert_warn_ratio


def adds_index(v: dict | None) -> bool:
    """The variant adds an index (or a skip index or projection) to a table."""
    if not isinstance(v, dict):
        return False
    return v.get("kind") in INDEX_KINDS or any(isinstance(s, str) and ADDS.search(s) for s in v.get("setup_sql") or [])


def _wins(f: dict) -> list[dict]:
    return [v for v in f.get("variants") or [] if isinstance(v, dict) and v.get("verdict") == "win"]


def only_indexes(f: dict) -> bool:
    """Every winning variant adds an index: no free fix won."""
    wins = _wins(f)
    return bool(wins) and all(adds_index(v) for v in wins)


def variant_of(f: dict) -> dict | None:
    """The winning variant the outcome judged (its insert side is the outcome's), else the first win."""
    wins = _wins(f)
    kind = ((f.get("outcome") or {}).get("evidence") or {}).get("kind")
    return next((v for v in wins if v.get("kind") == kind and adds_index(v)), next((v for v in wins if adds_index(v)), None))


def is_index(o: dict | None) -> bool:
    """An outcome (a finding's or an advisor suggestion's) that is an index to add."""
    o = o if isinstance(o, dict) else {}
    return o.get("state") == "fixed" and isinstance((o.get("evidence") or {}).get(MARK), dict)


def promote(findings: list[dict]) -> int:
    """Verified statement findings whose only blocker is an index's insert side become fixed (weighed next by worth.py)."""
    n = 0
    for f in findings:
        o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
        if f.get("status") != "verified" or o.get("state") != "blocked" or o.get("reason") not in INSERT_SIDE or not only_indexes(f):
            continue
        ev = {k: v for k, v in (o.get("evidence") or {}).items() if k != "trade_off"}
        f["outcome"] = {**{k: v for k, v in o.items() if k not in ("blockers", "next_step")}, "state": "fixed", "reason": "verified",
                        "evidence": {**ev, "was": o.get("reason")}}
        n += 1
    return n


def promote_verdict(v: dict) -> dict:
    """An advisor suggestion's verdict blocked on its insert side, as a fixed one (advisor_worth weighs it next)."""
    ev = {k: x for k, x in (v.get("evidence") or {}).items() if k not in ("trade_off", "insert_time_ratio_range")}
    return {**v, "state": "fixed", "reason": "verified", "evidence": {**ev, "was": v.get("reason")}}


def _num(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def facts(before_ms, after_ms, ic: dict | None, settings: dict | None, near: dict | None = None, at_rows: int = 0,
          storage_bytes=None) -> dict:
    """{before_ms, after_ms, speedup, insert_time_ratio, storage_ratio, index_bytes, warn, ...}: what an index to add shows."""
    cfg = settings or {}
    b, a = _num(before_ms), _num(after_ms)
    ic = ic if isinstance(ic, dict) else {}
    warn_at = _num(cfg.get("index_insert_warn_ratio", WARN_RATIO)) or WARN_RATIO
    ins = ic.get("insert_time_ratio") if ic.get("measured") else None
    out = {"before_ms": round(b, 3), "after_ms": round(a, 3), "speedup": round(b / a, 2) if a > 0 else None, "time_measured": b > 0,
           "insert_time_ratio": ins, "insert_measured": bool(ic.get("measured")),
           "storage_ratio": ic.get("storage_ratio"), "index_bytes": ic.get("index_bytes") if ic.get("index_bytes") is not None else storage_bytes,
           "warn": isinstance(ins, (int, float)) and ins > warn_at, "warn_ratio": warn_at}
    if at_rows:
        out["at_rows"] = int(at_rows)
    if near:
        out["near_index"] = near
    return out


def near_index(key: dict | None, existing: list[tuple[str, dict]]) -> dict | None:
    """The existing index that leads with the most of the proposed key's leading columns (in order): {name, columns,
    shared, of, covers_key}. `covers_key`: it already starts with every key column (the new one adds INCLUDE columns or a
    predicate)."""
    if not key or not key.get("columns"):
        return None
    best = None
    for name, x in existing:
        if not x or x.get("table") != key.get("table") or x.get("method") != key.get("method"):
            continue
        n = 0
        for c1, c2 in zip(key["columns"], x["columns"]):
            if c1 != c2:
                break
            n += 1
        if n and (best is None or n > best["shared"]):
            best = {"name": name, "columns": list(x["columns"]), "shared": n, "of": len(key["columns"]), "covers_key": n == len(key["columns"])}
    return best


def _time_of(v: dict) -> tuple[float, float, int]:
    scales = [s for s in v.get("scales") or [] if (s.get("baseline") or {}).get("ok") and (s.get("variant") or {}).get("ok")]
    if not scales:
        return 0.0, 0.0, 0
    s = scales[-1]
    return _num(s["baseline"].get("duration_ms")), _num(s["variant"].get("duration_ms")), int(_num(s.get("rows")))


def mark(findings: list[dict], settings: dict | None, inventory: dict | None = None) -> dict:
    """Every verified statement finding still Fixed whose winning variants all add an index: `evidence.index_suggestion`,
    or a low value fix when its read time is not saved. Returns {indexes, time_not_saved}."""
    from . import precision, worth
    cfg = settings or {}
    kept = _num(cfg.get("negligible_kept_share", 0.6)) or 0.6
    counts = {"indexes": 0, "time_not_saved": 0}
    for f in findings:
        o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
        if f.get("status") != "verified" or o.get("state") != "fixed" or not only_indexes(f) or precision.is_possible(o) \
                or precision.is_good_practice(o):
            continue
        v = variant_of(f)
        before, after, rows = _time_of(v or {})
        ev = o.get("evidence") or {}
        # Scale rows can be the largest table in the whole sandbox. Prefer
        # the measured statement's own size when it describes this same run.
        measured = ev.get("worth") or {}
        if (measured.get("at_rows") and measured.get("before_ms") == round(before, 3)
                and measured.get("after_ms") == round(after, 3)):
            rows = int(measured["at_rows"])
        if before > 0 and after > before * kept:
            f["outcome"] = {**o, "state": "nothing_to_gain", "reason": worth.NEGLIGIBLE,
                            "evidence": {**ev, "why": "time_not_saved", "verified": True,
                                         "read_time_ms": [round(before, 3), round(after, 3)], "negligible_kept_share": kept}}
            counts["time_not_saved"] += 1
            continue
        key = worth.proposed_index(v) if v and v.get("kind") in worth.INDEX_KINDS else None
        if key is None and v:
            from .access_postgres import new_index
            ix = new_index([s for s in v.get("setup_sql") or [] if isinstance(s, str)])
            key = worth.index_key(ix) if ix else None
        have = [(x.get("name"), x["key"]) for x in worth.existing_indexes(f, inventory)] if key else []
        ic = ev.get("insert_cost") if isinstance(ev.get("insert_cost"), dict) else (v or {}).get("insert_cost")
        o.setdefault("evidence", {})[MARK] = facts(before, after, ic, cfg, near_index(key, have), rows, (v or {}).get("storage_delta_bytes"))
        counts["indexes"] += 1
    return counts


def mark_suggestion(s: dict, m: dict | None, settings: dict | None, existing: list[tuple[str, dict]]) -> None:
    """An advisor suggestion still Fixed: `verdict.evidence.index_suggestion` from its saving (advisor_worth.saving)."""
    from . import advisor_worth
    m = m or advisor_worth.saving(s)
    near = near_index(advisor_worth._key(s), existing)
    s["verdict"].setdefault("evidence", {})[MARK] = facts(m.get("before_ms"), m.get("after_ms"), s.get("write_cost"), settings, near,
                                                          int(m.get("at_rows") or 0), (s.get("size") or {}).get("index_bytes"))


def ch_outcome(s: dict, o: dict, rec: dict | None, settings: dict | None = None) -> dict:
    """A ClickHouse skip index or projection the sandbox verified (`verified`, or blocked on its insert side alone; a read
    side counted on production stays as judged): state fixed with `evidence.index_suggestion`, read time summed over the
    statements it won (whole milliseconds on ClickHouse: shown, not judged)."""
    ev = o.get("evidence") or {}
    if s.get("kind") not in ("skip_index", "projection") or not rec or str(ev.get("basis") or "").startswith("production") \
            or o.get("reason") not in ("verified", *INSERT_SIDE):
        return o
    won = [r for r in rec.get("statements") or [] if r.get("serves") and r.get("typical") and r["typical"].get("verdict") == "win"]
    before = sum(_num((r["typical"].get("before") or {}).get("duration_ms")) for r in won)
    after = sum(_num((r["typical"].get("after") or {}).get("duration_ms")) for r in won)
    ic = rec.get("insert_cost") if isinstance(rec.get("insert_cost"), dict) else None
    out = {**{k: v for k, v in ev.items() if k != "trade_off"}, MARK: facts(before, after, ic, settings)}
    if o.get("reason") != "verified":
        out["was"] = o.get("reason")
    ratio = (ic or {}).get("insert_time_ratio")
    return {**o, "state": "fixed", "reason": "verified", "evidence": out,
            "words": "reads less on the statements it serves, the same rows; an index to add: it costs write time and storage"
                     + (f" (inserts x{ratio:g})" if isinstance(ratio, (int, float)) else "")}


# ---- what is shown ---------------------------------------------------------------------------------------------------

def items(findings: list[dict], suggestions: list[dict] | None = None) -> list[dict]:
    """The indexes to add of one report: statement findings and the advisor's suggestions (an advisor twin of a statement
    finding's index is already `same_as_another`), each {id, table, ddl, where, ...facts}, the largest speed-up first."""
    from . import fixgroups
    out = []
    for f in findings or []:
        if fixgroups.proof_state(f) != "index":
            continue
        v = variant_of(f) or {}
        ddl = next((s for s in v.get("setup_sql") or [] if isinstance(s, str) and ADDS.search(s)), "")
        site = f.get("site") or {}
        # the call sites of findings whose index this one serves too (worth.py `also_serves`): one index, more places
        also = [x for x in (f["outcome"].get("evidence") or {}).get("also_serves") or [] if isinstance(x, dict) and x.get("file")]
        places = ([f"{str(site.get('file')).split('/')[-1]}:{site.get('line')}"] if site.get("file") else []) + \
            [f"{str(x['file']).split('/')[-1]}:{x.get('line')}" for x in also]
        out.append({"id": f.get("finding"), "table": ", ".join(str(t) for t in f.get("tables") or []), "ddl": " ".join(ddl.split()),
                    "where": ", ".join(places[:4]) + (f" +{len(places) - 4}" if len(places) > 4 else ""),
                    "rewrite": v.get("kind") not in INDEX_KINDS, **(f["outcome"]["evidence"][MARK])})
    for s in suggestions or []:
        o = s.get("outcome") if isinstance(s.get("outcome"), dict) else {}
        if not is_index(o):
            continue
        won = [x for x in s.get("serves") or [] if isinstance(x, dict) and x.get("verdict") == "win" and x.get("file")]
        out.append({"id": s.get("id"), "table": s.get("table"), "ddl": " ".join(str((s.get("ddl") or [""])[0]).split()),
                    "where": ", ".join(f"{str(x['file']).split('/')[-1]}:{x.get('line')}" for x in won[:3]),
                    "rewrite": False, **o["evidence"][MARK]})
    return sorted(out, key=lambda x: -(x.get("speedup") or 0))


def words(x: dict) -> str:
    """'3.54 -> 1.74 ms (x2.0 faster) · inserts x1.25 · storage +23% (37 MB) · existing conversations_identity leads with
    3 of 3 key columns'"""
    from .report import human_bytes
    if not x.get("time_measured", True):
        parts = ["read time not measured"]
    else:
        parts = [f"read {x['before_ms']:g} -> {x['after_ms']:g} ms" + (f" at {int(x['at_rows']):,} rows" if x.get("at_rows") else "")
                 + (f" (x{x['speedup']:g} faster)" if x.get("speedup") else "")]
    if x.get("insert_time_ratio") is not None:
        parts.append(f"inserts x{x['insert_time_ratio']:g}" + (" slower, over the warning ratio" if x.get("warn") else ""))
    else:
        parts.append("insert cost not measured")
    if x.get("storage_ratio"):
        parts.append(f"storage +{(float(x['storage_ratio']) - 1) * 100:.0f}%" + (f" ({human_bytes(x['index_bytes'])} index)" if x.get("index_bytes") else ""))
    elif x.get("index_bytes"):
        parts.append(f"index {human_bytes(x['index_bytes'])}")
    n = x.get("near_index")
    if n:
        parts.append(f"existing {n.get('name') or 'index'} already leads with {n['shared']} of its {n['of']} key column{'s' if n['of'] != 1 else ''}")
    return " · ".join(parts)


def html(data: dict) -> str:
    """The "Indexes to add" section of report.html: one count line, the items in a compact table."""
    from .report import e, tag
    findings = [f for f in data.get("findings") or [] if (f.get("kind") or "query") == "query"]
    rows = items(findings, data.get("table_suggestions"))
    if not rows:
        return ""
    body = "".join(
        f"<tr><td>{e(x['id'])}</td><td><code>{e(x['ddl'][:260])}</code>{tag('with a rewrite') if x.get('rewrite') else ''}"
        f"<div class=muted><code>{e(x['where'])}</code></div></td>"
        f"<td class=num>{x['before_ms']:g} → {x['after_ms']:g} ms" + (f"<br><b>x{x['speedup']:g}</b>" if x.get("speedup") else "") + "</td>"
        f"<td class=num>{'x' + format(x['insert_time_ratio'], 'g') if x.get('insert_time_ratio') is not None else 'not measured'}"
        f"{tag('over x' + format(x['warn_ratio'], 'g'), 'failed') if x.get('warn') else ''}</td>"
        f"<td class=num>{'+' + format((float(x['storage_ratio']) - 1) * 100, '.0f') + '%' if x.get('storage_ratio') else '-'}</td>"
        f"<td>{e(near_words(x.get('near_index')))}</td></tr>" for x in rows)
    warn = sum(1 for x in rows if x.get("warn"))
    return (f"<h2>Indexes to add · {len(rows)}</h2><p class=sub>Verified in the sandbox: the same rows, read faster. Each costs write time "
            f"and storage{f'; {warn} slow inserts past the warning ratio' if warn else ''}. Not counted as fixes.</p>"
            "<div class=wrap><table><tr><th>Id</th><th>Index</th><th class=num>Read time</th><th class=num>Inserts</th>"
            f"<th class=num>Storage</th><th>Existing index</th></tr>{body}</table></div>")


def near_words(n: dict | None) -> str:
    if not n:
        return "none leads with its columns"
    name = n.get("name") or "an existing index"
    if n.get("covers_key"):
        return f"{name} already has its key columns; this one adds stored columns or a predicate"
    return f"{name} leads with {n['shared']} of its {n['of']} key columns"
