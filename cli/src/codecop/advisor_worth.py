"""The PostgreSQL index advisor's Fixed suggestions, weighed the way worth.py weighs statement findings.

After each suggestion has its verdict (advisor.verdict_of), over the whole document:

  one index, one fix   Fixed suggestions on one table that are the same index in another column order (a permutation of
                       the same key columns), a covering twin (the same key with INCLUDE columns) or a prefix of another
                       one's key are alternatives: the one kept serves the most statements (won), then costs inserts the
                       least, then has the fewest columns. The others end nothing_to_gain / `same_as_another`, each with the
                       suggestion kept and the statements it served; the kept one lists the alternatives.
  already indexed      ("Low value fix", reason already indexed) the kept suggestion extends an index the table already has
                       (worth.extends: every key column of the existing index is among the suggestion's) and every
                       statement it won still reads at least `negligible_kept_share` of its rows: the existing index already
                       finds them, the new one saves a sort or heap visits. nothing_to_gain / `already_indexed`.
  negligible           ("Low value fix") the kept suggestion's saving per run of the statement it helps most is under
                       `negligible_saved_ms` (sub-millisecond) at
                       the size measured (the advisor measures one size, so no growth is known: "at this size"), or every
                       statement it won still reads and takes most of what it did: nothing_to_gain / `negligible_gain`.

Thresholds: blockers.DEFAULTS (`[blockers]` of codecop.toml).
"""

from __future__ import annotations

from . import worth


def _key(s: dict) -> dict | None:
    k = s.get("key") or {}
    cols = [c.get("column") if isinstance(c, dict) else c for c in k.get("columns") or []]
    return worth.index_key({"table": s.get("table"), "columns": cols, "include": k.get("include") or [], "where": k.get("where") or "",
                            "method": k.get("method") or "btree"})


def _won(s: dict) -> list[dict]:
    return [x for x in s.get("serves") or [] if x.get("role") == "measured"
            and (x.get("honest_verdict") or x.get("verdict")) == "win" and (x.get("before") or {}).get("ok") and (x.get("after") or {}).get("ok")]


def _insert_ratio(s: dict) -> float:
    wc = s.get("write_cost") or {}
    r = wc.get("insert_time_ratio")
    return float(r) if isinstance(r, (int, float)) else 9.9


def related(a: dict, b: dict) -> bool:
    """Two keys of one table that are one index for counting: a permutation of the same columns, or one serves the other
    (the same key with other INCLUDE columns, or a prefix)."""
    if not a or not b or a["table"] != b["table"] or a["method"] != b["method"] or a["where"] != b["where"]:
        return False
    return sorted(a["columns"]) == sorted(b["columns"]) or worth.served_by(a, b) or worth.served_by(b, a)


def saving(s: dict) -> dict:
    """{saved_ms, before_ms, after_ms, rows_read, kept_share, statements} over the statements the suggestion won."""
    won = _won(s)
    before = sum(float(x["before"].get("duration_ms") or 0) for x in won)
    after = sum(float(x["after"].get("duration_ms") or 0) for x in won)
    rb = sum(int(x["before"].get("read_rows") or 0) for x in won)
    ra = sum(int(x["after"].get("read_rows") or 0) for x in won)
    shares = [min(int(x["after"].get("read_rows") or 0) / max(int(x["before"].get("read_rows") or 0), 1),
                  float(x["after"].get("duration_ms") or 0) / max(float(x["before"].get("duration_ms") or 0), 1e-9)) for x in won]
    each = [max(float(x["before"].get("duration_ms") or 0) - float(x["after"].get("duration_ms") or 0), 0.0) for x in won]
    return {"saved_ms": round(max(each), 3) if each else 0.0, "saved_ms_all_statements": round(max(before - after, 0.0), 3),
            "before_ms": round(before, 3), "after_ms": round(after, 3),
            "rows_read": [rb, ra], "kept_share": round(min(shares), 4) if shares else None, "statements": len(won),
            "measured_at": "one size (the advisor's scale): growth not measured"}


def statement_indexes(rank: dict | None, bench: dict | None) -> list[dict]:
    """The indexes statement findings proposed and won with at the bench's largest scale: [{finding, key}] (worth.index_key)."""
    scales = (bench or {}).get("scales") or []
    if not scales:
        return []
    records = {f.get("finding"): f for f in scales[-1].get("findings") or []}
    out = []
    for c in (rank or {}).get("candidates") or []:
        rec = records.get(c.get("finding"))
        if not rec or not (rec.get("baseline") or {}).get("ok"):
            continue
        for i, v in enumerate(c.get("variants") or []):
            got = (rec.get("variants") or [])[i] if i < len(rec.get("variants") or []) else None
            if not got or got.get("verdict") != "win":
                continue
            k = worth.proposed_index(v)
            if k:
                out.append({"finding": c.get("finding"), "key": k})
    return out


def statement_indexes_of(out_dir) -> list[dict]:
    """statement_indexes from an out dir's rank.json and bench.json ([] when either is missing)."""
    import json
    from pathlib import Path
    try:
        return statement_indexes(json.loads((Path(out_dir) / "rank.json").read_text()), json.loads((Path(out_dir) / "bench.json").read_text()))
    except (OSError, ValueError):
        return []


def apply(doc: dict, settings: dict | None = None, plausible: dict[str, tuple[int, str]] | None = None,
          measured_rows: dict[str, int] | None = None, frequency: dict[str, dict] | None = None,
          statement_indexes: list[dict] | None = None) -> dict:
    """Change, in place, the verdicts of Fixed suggestions that are alternatives of another, or negligible. Returns counts.
    `plausible`: table -> (rows it plausibly reaches, where from); `measured_rows`: table -> rows at the advisor's scale.
    A table measured larger than it plausibly gets has its saving scaled down to that size (linearly: the advisor measures
    one size, so no growth is known); a larger plausible size is said, not projected."""
    from .blockers import settings_of
    cfg = settings_of(settings)
    sugg = [s for s in doc.get("table_suggestions") or [] if (s.get("verdict") or {}).get("state") == "fixed"]
    counts = {"same_as_another": 0, "negligible_gain": 0, "kept": 0}
    keys = {id(s): _key(s) for s in sugg}
    order = sorted(sugg, key=lambda s: (-len(_won(s)), _insert_ratio(s), len((keys[id(s)] or {}).get("columns") or []), s.get("id") or ""))
    kept: list[dict] = []
    for s in order:
        k = keys[id(s)]
        twin = next((x for x in statement_indexes or [] if related(k, x.get("key"))), None)
        if twin is not None:
            # the index of a statement finding that won with it: one fix, counted with that finding
            v = s["verdict"]
            s["verdict"] = {"state": "nothing_to_gain", "reason": "same_as_another", "from": "sandbox",
                            "evidence": {**(v.get("evidence") or {}), "same_fix_as": twin.get("finding"), "same_fix_of": "statement_finding",
                                         "statements_served": [x.get("statement") for x in _won(s)], "verified": True}}
            counts["same_as_another"] += 1
            continue
        best = next((g for g in kept if related(k, keys[id(g)])), None)
        if best is None:
            kept.append(s)
            continue
        v = s["verdict"]
        mine = [x.get("statement") for x in _won(s)]
        s["verdict"] = {"state": "nothing_to_gain", "reason": "same_as_another", "from": "sandbox",
                        "evidence": {**(v.get("evidence") or {}), "same_fix_as": best.get("id"), "statements_served": mine, "verified": True}}
        best["verdict"].setdefault("evidence", {}).setdefault("alternatives", []).append(
            {"id": s.get("id"), "ddl": (s.get("ddl") or [""])[0], "statements_served": mine,
             "insert_time_ratio": (s.get("write_cost") or {}).get("insert_time_ratio")})
        counts["same_as_another"] += 1
    min_ms, share = float(cfg["negligible_saved_ms"]), float(cfg["negligible_kept_share"])
    existing = {}
    for t in doc.get("tables") or []:
        existing[worth.short(t.get("table"))] = [
            (ix.get("name"), worth.index_key({"table": t.get("table"), "columns": [str(c) for c in ix.get("columns") or []],
                                              "include": ix.get("include") or [], "where": ix.get("where") or "", "method": ix.get("method") or "btree"}))
            for ix in t.get("existing_indexes") or [] if not str(ix.get("name") or "").lower().startswith("codecop_")]
    counts["already_indexed"] = 0
    still = []
    for s in kept:
        k = keys[id(s)]
        won = _won(s)
        ext = sorted(((n, x) for n, x in existing.get((k or {}).get("table"), []) if x and worth.extends(k, x)), key=lambda nx: -len(nx[1]["columns"]))
        kept_rows = [int(x["after"].get("read_rows") or 0) / max(int(x["before"].get("read_rows") or 0), 1) for x in won]
        if ext and won and min(kept_rows) >= share:
            v = s["verdict"]
            s["verdict"] = {"state": "nothing_to_gain", "reason": "already_indexed", "from": "sandbox",
                            "evidence": {**(v.get("evidence") or {}), "existing_index": ext[0][0], "existing_columns": ext[0][1]["columns"],
                                         "existing_index_is": "extended", "proposed_columns": k["columns"],
                                         "rows_kept": round(min(kept_rows), 4), "worth": saving(s), "verified": True}}
            counts["already_indexed"] += 1
            continue
        still.append(s)
    for s in still:
        m = saving(s)
        if not m["before_ms"]:
            counts["kept"] += 1     # no time was measured: nothing to weigh the saving with
            continue
        t = worth.short(s.get("table"))
        size, basis = (plausible or {}).get(t, (0, ""))
        at = int((measured_rows or {}).get(t) or 0)
        if size and at:
            m.update(at_rows=at, plausible_rows=int(size), plausible_from=basis)
            if size < at:
                m["saved_ms_at_plausible"] = round(m["saved_ms"] * size / at, 3)
                m["saved_ms"] = m["saved_ms_at_plausible"]
        v = s["verdict"]
        v.setdefault("evidence", {})["worth"] = m
        days = [worth.runs_per_day((frequency or {}).get(sid)) for x in _won(s) for sid in (x.get("site_ids") or [None])[:1]]
        per_day = max(d for d, _ in days) if days and all(d for d, _ in days) else None
        if per_day:
            m.update(runs_per_day=per_day, runs_basis=next(b for d, b in days if d == per_day),
                     saved_s_per_day=round(m["saved_ms"] * per_day / 1000, 3))
        rare = bool(per_day) and m["saved_ms"] * per_day / 1000 < float(cfg["negligible_scheduled_s_per_day"])
        if m["statements"] and (m["saved_ms"] < min_ms or rare or (m["kept_share"] is not None and m["kept_share"] > share)):
            s["verdict"] = {"state": "nothing_to_gain", "reason": "negligible_gain", "from": "sandbox",
                            "evidence": {**(v.get("evidence") or {}),
                                         "why": "small_saving" if m["saved_ms"] < min_ms else "rare_schedule" if rare else "constant_factor",
                                         "thresholds": {"negligible_saved_ms": min_ms, "negligible_kept_share": share}, "verified": True}}
            counts["negligible_gain"] += 1
        else:
            counts["kept"] += 1
    return counts
