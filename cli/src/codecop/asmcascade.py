"""Assemble, fast tier first: a statement built at run time is written out by the fast tier, and its answer is kept only
when code can check it; everything else goes to the scan's model (the best tier) as before.

The assemble step is mechanical: read a builder and write the statement it sends. What it returns can be checked
without a model, so the fast tier's answer is kept only when
  - it is a whole statement that parses for the engine,
  - every table it reads is one the repository defines or the run already knows (an inferred definition the answer
    itself made up does not count),
  - it reads every table the call site's own static text names (it is the statement of that call site, not another).
An answer that fails a check, and every entry the fast tier declined, is asked again of the scan's model with nothing
reused. Measured on 36 stored best-tier inputs of a large repository: the fast tier kept 15, the best tier answered
the other 21; 0.52 of the best tier's cost, same tables on 26 of 27, median text similarity 1.00.

`[agent] assemble_fast_first` (default true) turns it on; `[agent] assemble_fast_share` is the share of the best
tier's price an assembled statement is planned at before this repository's ledger knows (default 0.6). The fast
tier is the provider's `fast` tier; it is used only when the scan's model is the best tier (a scan given another model
asks that model alone, as before).
"""

from __future__ import annotations

import json
from pathlib import Path

FAST_TIER = "fast"


def _short(name) -> str:
    return str(name or "").replace('"', "").replace("`", "").split(".")[-1].lower()


def check(sql: str, engine: str, site_tables, known: set[str]) -> str | None:
    """None when the answer passes, else why not (does_not_parse, unknown_table, misses_site_table). Pure."""
    from .sqlinfo import analyze
    if not (sql or "").strip():
        return "no_statement"
    info = analyze(sql, engine, False)
    if not info.parse_ok or info.kind != "select":
        return "does_not_parse"
    tables = {_short(t) for t in info.tables or []}
    if not tables or not tables <= known:
        return "unknown_table"
    if not {_short(t) for t in site_tables or []} <= tables:
        return "misses_site_table"
    return None


def known_tables(out_dir: Path, inventory: dict) -> set[str]:
    """The tables known before the fast tier answers: the repository's and every definition the run holds already
    (an earlier answer's inferred one too). Taken before the fast pass, so a table only its answer made up is unknown."""
    rank = json.loads((Path(out_dir) / "rank.json").read_text()) if (Path(out_dir) / "rank.json").exists() else {}
    return {_short(t.get("name")) for t in inventory.get("tables") or []} | \
        {_short(d.get("name")) for d in rank.get("table_definitions") or []}


def split(out_dir: Path, ids: list[str], inventory: dict, engine: str, *, since: str = "",
          known: set[str]) -> tuple[list[str], list[str], dict[str, str]]:
    """(kept, to ask the scan's model, {id: why}) after a fast-tier assemble pass over `ids` that started at `since`
    (ISO time): only answers stored by that pass count (agent_verdicts.json, kind rank:assembled); `known` from
    known_tables() before it."""
    v = json.loads((Path(out_dir) / "agent_verdicts.json").read_text()) if (Path(out_dir) / "agent_verdicts.json").exists() else {}
    latest: dict[str, dict] = {}
    for x in (v.get("verdicts") or {}).values():
        if isinstance(x, dict) and x.get("kind") == "rank:assembled" and str(x.get("at") or "") >= since:
            if x.get("id") not in latest or str(x.get("at")) > str(latest[x["id"]].get("at")):
                latest[x["id"]] = x
    sites = {s.get("id"): s for s in inventory.get("call_sites") or []}
    kept, rest, why = [], [], {}
    for i in ids:
        x = latest.get(i)
        if not x or x.get("answer") != "candidate":
            rest.append(i)
            why[i] = "declined" if x else "not answered"
            continue
        bad = check(((x.get("candidate") or {}).get("baseline_sql")) or "", engine, (sites.get(i) or {}).get("tables"), known)
        if bad:
            rest.append(i)
            why[i] = bad
        else:
            kept.append(i)
    return kept, rest, why
