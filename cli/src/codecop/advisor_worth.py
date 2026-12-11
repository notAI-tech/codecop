"""The PostgreSQL index advisor's Fixed suggestions, weighed the way worth.py weighs statement findings.

After each suggestion has its verdict (advisor.verdict_of), over the whole document:

  one index, one fix   Fixed suggestions on one table that are the same index in another column order (a permutation of
                       the same key columns), a covering twin (the same key with INCLUDE columns), a prefix of another
                       one's key, or a partial index whose key a full one starts with (the full one is kept) are alternatives: the one kept serves the most statements (won), then costs inserts the
                       least, then has the fewest columns. The others end nothing_to_gain / `same_as_another`, each with the
                       suggestion kept and the statements it served; the kept one lists the alternatives.
  already indexed      ("Low value fix", reason already indexed) the kept suggestion extends an index the table already has
                       (worth.extends: every key column of the existing index is among the suggestion's) and every
                       statement it won still reads at least `negligible_kept_share` of its rows: the existing index already
                       finds them, the new one saves a sort or heap visits. nothing_to_gain / `already_indexed`.
                       A suggestion not Fixed whose key columns lead an existing index (led_by_existing) is the same:
                       it proposes what is there (`existing_index_is: "leads"`).
  negligible           ("Low value fix") the kept suggestion's saving per run of the statement it helps most is under
                       `negligible_saved_ms` (sub-millisecond) at
                       the size measured (the advisor measures one size, so no growth is known: "at this size"), or every
                       statement it won still takes most of the time it did (read time decides, fewer rows alone do
                       not): nothing_to_gain / `negligible_gain`. A suggestion blocked on its insert side alone
                       (`INSERT_SIDE`) is weighed as a Fixed one (`was`: that reason); one still Fixed is an index to add
                       (indexadd.py: `evidence.index_suggestion`), never counted as a fix.

  grows                a saving under `negligible_saved_ms` at the advisor's size that the bench measured again on a
                       larger table (advisor_growth.py, the record's `growth`, of the kept suggestion or one of its
                       orderings): when the larger table gave the same results, the saving there reaches the threshold and
                       grows with the rows (mattersfrom.fit over the two sizes), and the code shows no cap on the table
                       (`grows_without_cap`), the suggestion stays Fixed, with the size it matters from as an estimate
                       (`matters_from`). Otherwise it is low value, with what the larger size showed.

  trade-off            a suggestion blocked because it slows other statements (`fix_slows_other_statements`) is weighed
                       like an insert-side one: when what it saves is negligible by the rules above, it is a low value
                       fix (`was`: that reason), not "Problem found, no fix yet".
  cheap at its size    a suggestion no index idea read less for, on a table measured larger than its stated or real size
                       (statedsizes.py), whose every statement would take under `negligible_saved_ms` at that size:
                       nothing_to_gain / already_cheap_measured with `at_stated_size` (cheap_at_size). A stated size at or
                       under the one measured also rules out "grows": the table does not get larger than that.

"already indexed" is for a suggestion that adds no key column the statement narrows its read with: one whose added key
columns cut the pages a won statement reads under `negligible_kept_share` is weighed like any other.

Thresholds: blockers.DEFAULTS (`[blockers]` of codecop.toml).
"""

from __future__ import annotations

from . import mattersfrom, worth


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


def covers_partial(full: dict, partial: dict) -> bool:
    """`full` (no WHERE) is the same index as the partial one for counting: same table and method, its key starts with
    all of the partial index's key columns, so it finds the partial one's rows by the same key."""
    return bool(full and partial and full["table"] == partial["table"] and not full["where"] and partial["where"]
                and worth.served_by(partial, full))


def saving(s: dict) -> dict:
    """{saved_ms, before_ms, after_ms, rows_read, kept_share, statements} over the statements the suggestion won."""
    won = _won(s)
    before = sum(float(x["before"].get("duration_ms") or 0) for x in won)
    after = sum(float(x["after"].get("duration_ms") or 0) for x in won)
    rb = sum(int(x["before"].get("read_rows") or 0) for x in won)
    ra = sum(int(x["after"].get("read_rows") or 0) for x in won)
    # read time decides (an index is paid for in write time and storage): fewer rows read at about the same time is a
    # constant factor
    shares = [float(x["after"].get("duration_ms") or 0) / max(float(x["before"].get("duration_ms") or 0), 1e-9) for x in won]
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
          statement_indexes: list[dict] | None = None, inventory: dict | None = None) -> dict:
    """Change, in place, the verdicts of Fixed suggestions that are alternatives of another, or negligible. Returns counts.
    `plausible`: table -> (rows it plausibly reaches, where from); `measured_rows`: table -> rows at the advisor's scale.
    A table measured larger than it plausibly gets has its saving scaled down to that size (linearly: the advisor measures
    one size, so no growth is known); a larger plausible size is said, not projected."""
    from .blockers import settings_of
    cfg = settings_of(settings)
    from . import indexadd
    # an index whose only cost is its insert side is weighed like any Fixed one: an index to add, never a trade-off for that
    for s in doc.get("table_suggestions") or []:
        v = s.get("verdict") or {}
        if v.get("state") == "blocked" and v.get("reason") in INSERT_SIDE:
            s["verdict"] = indexadd.promote_verdict(v)
    sugg = [s for s in doc.get("table_suggestions") or [] if (s.get("verdict") or {}).get("state") == "fixed"]
    by_id = {s.get("id"): s for s in doc.get("table_suggestions") or []}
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
        best = next((g for g in kept if related(k, keys[id(g)]) or covers_partial(keys[id(g)], k)), None)
        if best is None:
            full_of = next((g for g in kept if covers_partial(k, keys[id(g)])), None)
            if full_of is None:
                kept.append(s)
                continue
            # a partial index kept first (it won more statements) that this full index on the same key serves: the full
            # one stands for both, counted once
            kept[kept.index(full_of)] = s
            s, best = full_of, s
        v = s["verdict"]
        mine = [x.get("statement") for x in _won(s)]
        s["verdict"] = {"state": "nothing_to_gain", "reason": "same_as_another", "from": "sandbox",
                        "evidence": {**(v.get("evidence") or {}), "same_fix_as": best.get("id"), "statements_served": mine, "verified": True}}
        best["verdict"].setdefault("evidence", {}).setdefault("alternatives", []).append(
            {"id": s.get("id"), "ddl": (s.get("ddl") or [""])[0], "statements_served": mine,
             "insert_time_ratio": (s.get("write_cost") or {}).get("insert_time_ratio")})
        counts["same_as_another"] += 1
    min_ms, share = float(cfg["negligible_saved_ms"]), float(cfg["negligible_kept_share"])
    existing = _existing_of(doc)
    counts["already_indexed"] = led_by_existing(doc, existing)
    still = []
    for s in kept:
        k = keys[id(s)]
        won = _won(s)
        ext = sorted(((n, x) for n, x in existing.get((k or {}).get("table"), []) if x and worth.extends(k, x)), key=lambda nx: -len(nx[1]["columns"]))
        kept_rows = [int(x["after"].get("read_rows") or 0) / max(int(x["before"].get("read_rows") or 0), 1) for x in won]
        # key columns the existing index does not have, that cut the pages a won statement reads: not the same index
        narrows = bool(ext) and any(c not in ext[0][1]["columns"] for c in (k or {}).get("columns") or []) and \
            any(_pages_share(x) < share for x in won)
        if ext and won and min(kept_rows) >= share and not narrows:
            v = s["verdict"]
            s["verdict"] = {"state": "nothing_to_gain", "reason": "already_indexed", "from": "sandbox",
                            "evidence": {**(v.get("evidence") or {}), "existing_index": ext[0][0], "existing_columns": ext[0][1]["columns"],
                                         "existing_index_is": "extended", "proposed_columns": k["columns"],
                                         "rows_kept": round(min(kept_rows), 4), "worth": saving(s), "verified": True}}
            counts["already_indexed"] += 1
            continue
        still.append(s)
    for s in still:
        m = _weighed(s, cfg, plausible, measured_rows, frequency)
        if m is None:
            counts["kept"] += 1     # no time was measured: nothing to weigh the saving with
            continue
        v = s["verdict"]
        v.setdefault("evidence", {})["worth"] = m
        why = _negligible(s, m, by_id, cfg, plausible, inventory)
        if why == "grows":
            counts["kept"] += 1
            counts["grows"] = counts.get("grows", 0) + 1
            continue
        if why:
            s["verdict"] = _low_value(v, why, min_ms, share)
            counts["negligible_gain"] += 1
        else:
            counts["kept"] += 1
            g = _growth_of(s, by_id) if m["statements"] else None
            if g is not None:
                # Fixed at the first size already: what the larger table showed is said with it
                v.setdefault("evidence", {})["grows"] = grown(s, g, m, cfg, plausible, inventory)
    # an ordering of a kept Fixed index that ended on the insert side's noise band is that index: counted once
    for s in doc.get("table_suggestions") or []:
        v = s.get("verdict") or {}
        if v.get("state") != "blocked" or v.get("reason") != "insert_cost_near_limit":
            continue
        best = next((g for g in kept if g["verdict"].get("state") == "fixed" and related(_key(s), keys[id(g)])), None)
        if best is not None:
            mine = [x.get("statement") for x in _won(s)]
            s["verdict"] = {"state": "nothing_to_gain", "reason": "same_as_another", "from": "sandbox",
                            "evidence": {**(v.get("evidence") or {}), "same_fix_as": best.get("id"), "was": "insert_cost_near_limit",
                                         "statements_served": mine, "verified": True}}
            best["verdict"].setdefault("evidence", {}).setdefault("alternatives", []).append(
                {"id": s.get("id"), "ddl": (s.get("ddl") or [""])[0], "statements_served": mine,
                 "insert_time_ratio": (s.get("write_cost") or {}).get("insert_time_ratio")})
            counts["same_as_another"] += 1
    # what is still Fixed is an index to add (indexadd.py): its read time at the largest size measured (the larger table's
    # when advisor_growth measured it again with the same results), insert and storage cost, the existing index it nearly is
    counts["index_suggestions"] = 0
    for s in doc.get("table_suggestions") or []:
        v = s.get("verdict") or {}
        if v.get("state") != "fixed":
            continue
        m = (v.get("evidence") or {}).get("worth") or saving(s)
        g = _growth_of(s, by_id)
        stm = [x for x in (g or {}).get("statements") or [] if (x.get("before") or {}).get("ok") and (x.get("after") or {}).get("ok")]
        if g and g.get("measured") and stm and all(x.get("results_match") is True for x in stm):
            m = {**m, "before_ms": round(sum(float(x["before"].get("duration_ms") or 0) for x in stm), 3),
                 "after_ms": round(sum(float(x["after"].get("duration_ms") or 0) for x in stm), 3), "at_rows": int((g.get("rows") or [0, 0])[-1])}
        indexadd.mark_suggestion(s, m, cfg, existing.get((_key(s) or {}).get("table"), []))
        counts["index_suggestions"] += 1
    # (from before indexes to add: an insert-side trade-off is promoted above, so what follows finds none; kept for a
    # document judged by an older build)
    # a trade-off on the insert side that saves next to nothing is a low value fix whatever its insert cost; one the larger
    # table shows growing stays the trade-off
    for s in doc.get("table_suggestions") or []:
        v = s.get("verdict") or {}
        if v.get("state") != "blocked" or v.get("reason") not in INSERT_SIDE + ("fix_slows_other_statements",):
            continue
        m = _weighed(s, cfg, plausible, measured_rows, frequency)
        if m is None:
            continue
        v.setdefault("evidence", {})["worth"] = m
        why = _negligible(s, m, by_id, cfg, plausible, inventory)
        if why and why != "grows":
            s["verdict"] = _low_value(v, why, min_ms, share, was=v.get("reason"))
            counts["negligible_gain"] += 1
    counts["cheap_at_stated_size"] = cheap_at_size(doc, cfg, plausible, measured_rows)
    name_costs(doc)
    return counts


def name_costs(doc: dict) -> None:
    """`evidence.cost` (tradeoff.py) on a trade-off suggestion and on one set aside as too small: its insert side (the
    write-class weighed `write_cost`) or the other statements it slows, so the label names it and "too small to matter"
    still says what the index would cost."""
    from . import tradeoff
    for s in doc.get("table_suggestions") or []:
        v = s.get("verdict") if isinstance(s.get("verdict"), dict) else {}
        ev = v.get("evidence") if isinstance(v.get("evidence"), dict) else None
        if ev is None or isinstance(ev.get("cost"), dict):
            continue
        if not (ev.get("trade_off") or (v.get("state") == "nothing_to_gain" and v.get("reason") == "negligible_gain")):
            continue
        m = ev.get("worth") if isinstance(ev.get("worth"), dict) else {}
        won = _won(s)
        saved = {"saved_ms": m["saved_ms"]} if isinstance(m.get("saved_ms"), (int, float)) else {}
        rb, ra = (m.get("rows_read") or [0, 0]) if isinstance(m.get("rows_read"), list) else (0, 0)
        if won and rb:
            saved["rows_read_ratio"] = round(ra / rb, 4)
        table = worth.short(s.get("table") or "")
        slows = "fix_slows_other_statements" in (v.get("reason"), ev.get("was"))
        c = (tradeoff.cost_of_outcome(v, table, saved or None) if slows else None) \
            or tradeoff.cost_of_insert(s.get("write_cost"), table, saved or None)
        if c:
            ev["cost"] = c


def _existing_of(doc: dict) -> dict[str, list[tuple]]:
    """table -> [(name, worth.index_key)] of the indexes the repository already defines (not CodeCop's own)."""
    existing = {}
    for t in doc.get("tables") or []:
        existing[worth.short(t.get("table"))] = [
            (ix.get("name"), worth.index_key({"table": t.get("table"), "columns": [str(c) for c in ix.get("columns") or []],
                                              "include": ix.get("include") or [], "where": ix.get("where") or "", "method": ix.get("method") or "btree"}))
            for ix in t.get("existing_indexes") or [] if not str(ix.get("name") or "").lower().startswith("codecop_")]
    return existing


def led_by_existing(doc: dict, existing: dict) -> int:
    """A suggestion not Fixed whose key columns lead an index the table already has (an ORM's composite index, a primary
    key or unique constraint of several columns), with the same partial predicate and its INCLUDE columns in that index,
    proposes what exists: nothing_to_gain / `already_indexed` (`existing_index_is: "leads"`), never "Problem found". A
    narrower copy of a wider index reads fewer bytes when read whole, a constant factor, not a problem. Returns how many."""
    n = 0
    for s in doc.get("table_suggestions") or []:
        v = s.get("verdict") or {}
        if v.get("state") not in ("blocked", "not_judged"):
            continue
        k = _key(s)
        if not k:
            continue
        led = next(((name, x) for name, x in existing.get(k["table"], []) if x and x["method"] == k["method"] and x["where"] == k["where"]
                    and x["columns"][:len(k["columns"])] == k["columns"] and set(k["include"]) <= set(x["columns"]) | set(x["include"])), None)
        if led is None:
            continue
        s["verdict"] = {"state": "nothing_to_gain", "reason": "already_indexed", "from": v.get("from") or "sandbox",
                        "evidence": {**(v.get("evidence") or {}), "was": v.get("reason"), "existing_index": led[0],
                                     "existing_columns": led[1]["columns"], "existing_index_is": "leads", "proposed_columns": k["columns"]}}
        n += 1
    return n


def cheap_at_size(doc: dict, cfg: dict, plausible: dict | None, measured_rows: dict | None) -> int:
    """"Problem found, no fix yet" needs a problem at the table's real size: a suggestion no index idea read less for,
    on a table measured larger than its stated or real size (statedsizes.KNOWN; never a profile estimate), whose every
    measured statement would take under `negligible_saved_ms` at that size (the time carried down linearly with the
    rows: the advisor measures one size) has nothing to fix there. nothing_to_gain / already_cheap_measured, with the
    size and the carried time (`at_stated_size`)."""
    from .statedsizes import known
    min_ms, n = float(cfg["negligible_saved_ms"]), 0
    for s in doc.get("table_suggestions") or []:
        v = s.get("verdict") or {}
        if v.get("state") != "blocked" or v.get("reason") not in ("no_variant_reads_less", "needs_partial_index_on_states"):
            continue
        t = worth.short(s.get("table"))
        size, basis = (plausible or {}).get(t, (0, ""))
        at = int((measured_rows or {}).get(t) or 0)
        ran = [x for x in s.get("serves") or [] if x.get("role") == "measured" and (x.get("before") or {}).get("ok")]
        if not known(basis) or not ran or not at or size >= at:
            continue
        carried = [float(x["before"].get("duration_ms") or 0) * size / at for x in ran]
        if max(carried) >= min_ms:
            continue
        s["verdict"] = {"state": "nothing_to_gain", "reason": "already_cheap_measured", "from": "sandbox",
                        "evidence": {**(v.get("evidence") or {}), "was": v.get("reason"),
                                     "at_stated_size": {"table": t, "rows": int(size), "basis": basis, "measured_rows": at,
                                                        "whole_run_ms": round(max(carried), 3), "negligible_saved_ms": min_ms,
                                                        "carried": "linearly with the rows (one size measured)"}}}
        n += 1
    return n


INSERT_SIDE = ("insert_cost_near_limit", "fix_costs_inserts")


def _weighed(s: dict, cfg: dict, plausible: dict | None, measured_rows: dict | None, frequency: dict | None) -> dict | None:
    """saving() carried down to a smaller plausible size, with the runs a day when known; None when no time was measured."""
    m = saving(s)
    if not m["before_ms"]:
        return None
    t = worth.short(s.get("table"))
    size, basis = (plausible or {}).get(t, (0, ""))
    at = int((measured_rows or {}).get(t) or 0)
    m["table"] = t
    if not size:
        m["size_assumed"] = True        # judged at the sandbox's rows: nobody gave the table's size (statedsizes.py)
    if size and at:
        m.update(at_rows=at, plausible_rows=int(size), plausible_from=basis)
        if size < at:
            m["saved_ms_at_plausible"] = round(m["saved_ms"] * size / at, 3)
            m["saved_ms"] = m["saved_ms_at_plausible"]
    days = [worth.runs_per_day((frequency or {}).get(sid)) for x in _won(s) for sid in (x.get("site_ids") or [None])[:1]]
    per_day = max(d for d, _ in days) if days and all(d for d, _ in days) else None
    if per_day:
        m.update(runs_per_day=per_day, runs_basis=next(b for d, b in days if d == per_day),
                 saved_s_per_day=round(m["saved_ms"] * per_day / 1000, 3))
    return m


def _negligible(s: dict, m: dict, by_id: dict, cfg: dict, plausible: dict | None, inventory: dict | None) -> str | None:
    """Why the saving is not worth an index ("small_saving", "rare_schedule", "constant_factor"), "grows" when it is small
    here and the larger table shows it growing (evidence.grows), else None."""
    if not m["statements"]:
        return None
    min_ms, share = float(cfg["negligible_saved_ms"]), float(cfg["negligible_kept_share"])
    rare = bool(m.get("runs_per_day")) and m["saved_ms"] * m["runs_per_day"] / 1000 < float(cfg["negligible_scheduled_s_per_day"])
    constant = m["kept_share"] is not None and m["kept_share"] > share
    # the read time on the larger table when advisor_growth measured it again with the same results decides: the share of
    # the time an index keeps changes with the rows (both ways)
    g = _growth_of(s, by_id)
    stm = [x for x in (g or {}).get("statements") or [] if (x.get("before") or {}).get("ok") and (x.get("after") or {}).get("ok")]
    if g and g.get("measured") and stm and all(x.get("results_match") is True for x in stm):
        b = sum(float(x["before"].get("duration_ms") or 0) for x in stm)
        if b > 0:
            m["kept_share_larger_table"] = round(sum(float(x["after"].get("duration_ms") or 0) for x in stm) / b, 4)
            constant = m["kept_share_larger_table"] > share
    from .statedsizes import known
    # a table a person or the real catalog put at or under the size measured does not grow past it: no "grows"
    capped = known(m.get("plausible_from")) and m.get("plausible_rows") is not None and m.get("at_rows") and m["plausible_rows"] <= m["at_rows"]
    if m["saved_ms"] < min_ms and not rare and not constant and not capped:
        g = _growth_of(s, by_id)
        if g is not None:
            judged = s["verdict"].setdefault("evidence", {})["grows"] = grown(s, g, m, cfg, plausible, inventory)
            if judged["fix"]:
                return "grows"
    if m["saved_ms"] < min_ms:
        return "small_saving"
    return "rare_schedule" if rare else "constant_factor" if constant else None


def _low_value(v: dict, why: str, min_ms: float, share: float, was: str | None = None) -> dict:
    ev = {**(v.get("evidence") or {}), "why": why, "thresholds": {"negligible_saved_ms": min_ms, "negligible_kept_share": share}, "verified": True}
    if was:
        ev["was"] = was
        ev.pop("trade_off", None)       # fixgroups.is_trade_off reads it
    return {"state": "nothing_to_gain", "reason": "negligible_gain", "from": "sandbox", "evidence": ev}


def _pages_share(x: dict) -> float:
    b = x.get("before_touched") or x.get("before") or {}
    a = x.get("after_touched") or x.get("after") or {}
    return int(a.get("pages") or 0) / max(int(b.get("pages") or 0), 1)


def _growth_of(s: dict, by_id: dict) -> dict | None:
    """The larger-table record of the suggestion, or of one of its orderings (the same index, measured once:
    advisor_growth.run); another form of the index counts only when it measured a statement this one won."""
    alts = [a for a in (by_id.get(a.get("id")) for a in ((s.get("verdict") or {}).get("evidence") or {}).get("alternatives") or []) if a]
    k, mine = _key(s), {x.get("statement") for x in _won(s)}
    twins = [x for x in by_id.values() if x is not s and all(x is not a for a in alts) and related(k, _key(x))]
    for x, twin in [(s, False), *((a, False) for a in alts), *((t, True) for t in twins)]:
        g = (x.get("measured") or {}).get("growth")
        if isinstance(g, dict) and (not twin or any(y.get("statement") in mine for y in g.get("statements") or [])):
            return {**g, "of": x.get("id")}
    return None


def grows_without_cap(table: str, inventory: dict | None) -> tuple[bool, str]:
    """Whether the code only adds rows to the table: an insert site of the application writes it and no delete of the
    application removes rows by a range or all of them (a retention job, a cleanup). (bool, words)."""
    if inventory is None:
        return False, "no inventory: whether the table grows is not known"
    want = worth.short(table)
    inserts, caps = 0, []
    for c in inventory.get("call_sites") or []:
        if c.get("is_test") or str(c.get("role") or "") in ("migration", "seed", "script", "tooling", "test", "fixture"):
            continue
        if want not in {worth.short(t) for t in (c.get("writes") or c.get("tables") or [])}:
            continue
        st = str(c.get("statement") or "")
        sql = str(c.get("sql") or "")
        if st in ("insert", "upsert", "merge", "copy"):
            inserts += 1
        elif st in ("delete", "truncate"):
            where = sql.upper().split(" WHERE ", 1)
            if st == "truncate" or len(where) < 2 or any(op in where[1] for op in ("<", ">", " NOT IN ", " IN (SELECT")):
                caps.append(f"{c.get('file')}:{c.get('line')}")
    if caps:
        return False, f"rows are deleted by a range or all at once ({', '.join(caps[:3])}): the table may be kept small"
    if not inserts:
        return False, "no insert site in the application: the table may not grow"
    return True, f"{inserts} insert site{'s' if inserts != 1 else ''} in the application and no delete of old rows: it only grows"


def grown(s: dict, g: dict, m: dict, cfg: dict, plausible: dict | None, inventory: dict | None) -> dict:
    """The judgement of a small saving the bench measured again on a larger table: {fix, words, ...}."""
    min_ms = float(cfg["negligible_saved_ms"])
    out: dict = {"of": g.get("of"), "measured": bool(g.get("measured"))}
    if not g.get("measured"):
        return {**out, "fix": False, "why": g.get("why") or "not_measured", "words": f"not measured on a larger table ({str(g.get('why') or 'not measured').replace('_', ' ')})"}
    rows0, rows1 = (int(x) for x in g["rows"])
    stm = [x for x in g.get("statements") or [] if (x.get("before") or {}).get("ok") and (x.get("after") or {}).get("ok")]
    same = bool(stm) and all(x.get("results_match") is True for x in stm)
    big = max((float(x["before"].get("duration_ms") or 0) - float(x["after"].get("duration_ms") or 0) for x in stm), default=0.0)
    first = {x.get("statement"): x for x in _won(s)}
    pts0, pts1 = [], []
    for key in ("read_bytes", "duration_ms"):
        b0 = sum(float(first[x["statement"]]["before"].get(key) or 0) - float(first[x["statement"]]["after"].get(key) or 0)
                 for x in stm if x.get("statement") in first)
        b1 = sum(float(x["before"].get(key) or 0) - float(x["after"].get(key) or 0) for x in stm)
        if b0 > 0 and b1 > 0:
            pts0, pts1 = [(rows0, b0)], [(rows1, b1)]
            out["basis"] = "bytes read saved" if key == "read_bytes" else "time saved"
            break
    fitted = mattersfrom.fit(pts0 + pts1) if pts0 else None
    t = worth.short(s.get("table"))
    open_ended, why = grows_without_cap(s.get("table") or "", inventory)
    size, basis = (plausible or {}).get(t, (0, ""))
    out.update(rows=[rows0, rows1], saved_ms=[round(float(m["saved_ms"]), 3), round(big, 3)], same_results=same,
               exponent=fitted["exponent"] if fitted else None, table_grows=open_ended, table_words=why)
    e = float(fitted["exponent"]) if fitted else 0.0
    mf = {"state": "estimate", "table": t, "measured_at": rows0, "now_ms": round(float(m["saved_ms"]), 3), "target_ms": min_ms,
          "target": f"{min_ms:g} ms per run", "basis": out.get("basis") or "the saving", "sizes": 2,
          "production": ({"rows": int(size), "from": basis or "profile estimate", "known": basis == "real catalog"} if size else None)}
    if fitted:
        mf.update(fit=fitted["fit"], exponent=e)
        if e > mattersfrom.CAP:
            mf.update(fit=f"linear (fitted rows^{e:.2f}, capped)", fitted_exponent=e, exponent=1.0)
    mf = mattersfrom._solve_into(mf, float(m["saved_ms"]), min_ms, float(mf.get("exponent") or 0.0), cfg) if fitted else \
        mattersfrom._finish({**mf, "state": "does_not_grow"})
    out["matters_from"] = mf
    small_known = bool(size) and basis == "real catalog" and mf.get("rows") and int(size) < int(mf["rows"])
    fix = same and big >= min_ms and e >= mattersfrom.FLAT and open_ended and not small_known
    head = f"saves {big:.2f} ms at {mattersfrom.human(rows1)} rows (measured on a larger table, same results)"
    if fix:
        n = mf.get("rows")
        mf["head"] = head
        mf["words"] = mattersfrom.words(mf)
        out["words"] = (f"{head}; the saving grows with the table ({mf.get('fit') or 'linear'}), from about "
                        f"{mattersfrom.human(n)} rows (est.); {why}" if n else f"{head}; {why}")
    elif not same:
        out["words"] = "the larger table did not give the same results with the index: not judged on it"
    elif big < min_ms or e < mattersfrom.FLAT:
        out["words"] = f"still small on a larger table ({big:.2f} ms at {mattersfrom.human(rows1)} rows): it does not grow toward a saving"
    elif small_known:
        out["words"] = f"the table is {int(size):,} rows ({basis}), under the size the saving matters from"
    else:
        out["words"] = f"{head}; {why}"
    out["fix"] = bool(fix)
    return out
