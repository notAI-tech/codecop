"""The count and tally forms on MongoDB (MONGODB.md 3.3): what count.py and reduce.py write as SQL, written as the
command the driver sends. Everything else is theirs: which sites (result_use: `length`, `tally`, `distinct`), the code's
reduction replayed on the documents (reduce.code_answer), the comparison and the outcome.

  length    the read's documents only counted: what `countDocuments(filter)` sends, a $match and a $group of one count
  tally     counters or sums over the documents, per key or in all: one $group by the keys with one $sum per counter
            (a counter under a test, `filter(d => d.c).length`, sums a $cond); JavaScript truthiness is kept: null, a
            missing field, false, 0 and "" do not pass
  distinct  a $group by the keys, then $count

The statement's sort, skip and limit stay in front of the $group, so the same documents are reduced; a limit nothing
sorts before is refused (which documents the code gets is not fixed). A walk over pages is the whole walk: no skip, no
limit. A read whose filter compares `_id` or a unique index's one field by equality returns at most one document.
"""

from __future__ import annotations

import json

FALSY = [None, False, 0, ""]


def _cmd(text: str) -> dict | None:
    try:
        cmd = json.loads(text)
    except (TypeError, ValueError):
        return None
    return cmd if isinstance(cmd, dict) else None


def _head(cmd: dict, walk: bool) -> tuple[str, list[dict] | None, str]:
    """(collection, the stages that give the code's documents, why not)."""
    if "find" in cmd:
        if cmd.get("limit") and not cmd.get("sort") and not walk:
            return "", None, "a limit nothing sorts before: which documents the code gets is not fixed"
        stages: list[dict] = [{"$match": cmd.get("filter") or {}}]
        if not walk:
            stages += [{"$sort": cmd["sort"]}] if cmd.get("sort") else []
            stages += [{"$skip": cmd["skip"]}] if cmd.get("skip") else []
            stages += [{"$limit": cmd["limit"]}] if cmd.get("limit") else []
        return str(cmd["find"]), stages, ""
    if "aggregate" in cmd and isinstance(cmd.get("pipeline"), list):
        stages = [s for s in cmd["pipeline"] if not (walk and isinstance(s, dict) and set(s) & {"$skip", "$limit"})]
        return str(cmd["aggregate"]), stages, ""
    return "", None, "not a find or an aggregate"


def candidate(s: dict, rank: dict) -> dict | None:
    """The baseline candidate of the site's command (one per distinct command; it names its first site only)."""
    return next((c for c in rank.get("candidates") or [] if c.get("baseline_sql") and c.get("sql_from") != "query_log"
                 and (str(c.get("id")) == str(s.get("id")) or c.get("original_sql") == s.get("sql"))), None)


def _aggregate(coll: str, stages: list[dict]) -> str:
    return json.dumps({"aggregate": coll, "cursor": {}, "pipeline": stages})


def _passes(when: dict) -> dict:
    field = "$" + when["col"]
    if when.get("eq") is not None:
        return {"$eq": [field, when["eq"]]}
    return {"$not": [{"$in": [{"$ifNull": [field, None]}, FALSY]}]}


def count_variant(text: str) -> tuple[dict | None, str]:
    cmd = _cmd(text)
    if cmd is None:
        return None, "not a MongoDB command"
    coll, stages, why = _head(cmd, False)
    if stages is None:
        return None, why
    return {"form": "count_in_database", "engine": "mongodb",
            "sql": _aggregate(coll, stages + [{"$group": {"_id": None, "codecop_n": {"$sum": 1}}}, {"$project": {"_id": 0}}])}, ""


def reduce_variant(text: str, use: str, spec: dict, walk: bool, form: str) -> tuple[dict | None, str]:
    from .reduce import keys_of
    cmd = _cmd(text)
    if cmd is None:
        return None, "not a MongoDB command"
    coll, stages, why = _head(cmd, walk)
    if stages is None:
        return None, why
    full = text if not walk else _aggregate(coll, stages) if "aggregate" in cmd else \
        json.dumps({k: v for k, v in cmd.items() if k not in ("skip", "limit")})
    keys = spec["keys"] if use == "distinct" else keys_of(spec)
    group: dict = {"_id": {f"k{i}": f"${k}" for i, k in enumerate(keys)} if keys else None}
    show: dict = {"_id": 0, **{f"codecop_k{i}": f"$_id.k{i}" for i in range(len(keys))}}
    if use == "distinct":
        tail = [{"$group": group}, {"$count": "codecop_n"}]
    else:
        for j, t in enumerate(spec["tallies"]):
            v = 1 if t["agg"] == "count" else f"${t['value']}"
            if t.get("when"):
                group[f"codecop_a{j}"] = {"$sum": {"$cond": [_passes(t["when"]), v, 0]}}
                if t["keys"]:
                    group[f"codecop_w{j}"] = {"$sum": {"$cond": [_passes(t["when"]), 1, 0]}}
                    show[f"codecop_w{j}"] = 1
            else:
                group[f"codecop_a{j}"] = {"$sum": v}
            show[f"codecop_a{j}"] = 1
        tail = [{"$group": group}, {"$project": show}]
    return {"form": form, "engine": "mongodb", "sql": _aggregate(coll, stages + tail), "code_sql": text, "full_sql": full,
            "cap": None, "walk": walk, "use": use, **spec}, ""


def unique_filter(text: str, defs: dict) -> str:
    """The field a read compares by equality that is `_id` or a unique index's one field ('' when none)."""
    cmd = _cmd(text) or {}
    flt = cmd.get("filter") if "find" in cmd else next((s["$match"] for s in cmd.get("pipeline") or []
                                                         if isinstance(s, dict) and "$match" in s), None)
    if not isinstance(flt, dict):
        return ""
    unique = {"_id"}
    for d in (defs or {}).values():
        spec = _cmd(d.get("create_sql") or "") or {}
        unique |= {ix["columns"][0] for ix in spec.get("indexes") or [] if ix.get("unique") and len(ix.get("columns") or []) == 1}
    for f in sorted(unique):
        v = flt.get(f)
        if v is not None and not (isinstance(v, dict) and set(v) - {"$eq"}):
            return f
    return ""


def fix_words(v: dict, model: str) -> str:
    """The aggregate as the application writes it with Mongoose (the measured pipeline, the names CodeCop gave left out)."""
    pipe = (_cmd(v.get("sql") or "") or {}).get("pipeline") or []
    shown = json.dumps([s for s in pipe if "$project" not in s], ensure_ascii=False).replace("codecop_", "")
    return f"{model or '<Model>'}.aggregate({shown}); what the code then does with the totals stays as it is"
