"""Findings that share one fix: "2 indexes fix 16 call sites" instead of 25 verified findings.

The same rule the console uses: a finding's fix is its verified variant (else its first);
two findings share it only when it is the same text-defined change: the same index (engine, table, method, columns and
their order, include, predicate, uniqueness), the same new sorting key of the same table, the same layout statements
(the object's own name aside) or the same rewritten statement (spacing aside). Never by similarity. Only a proven
finding counts as a proven call site (`proof_state`: verified, and its outcome says Fixed).
"""

from __future__ import annotations

import re

from .access_postgres import new_index

INDEX_KINDS = {"index", "btree_index", "covering_index", "partial_index", "expression_index"}
ORDER_KINDS = {"ordering_key", "sorting_key"}
LAYOUT_KINDS = {"skip_index", "projection", "partition_key", "partitioning", "materialized_view", "column_type"}
TRADE_OFF_REASONS = {"fix_costs_inserts", "insert_cost_near_limit", "fix_costs_memory", "fix_costs_cpu", "resource_cost_near_limit"}
_NAME = re.compile(r"\bADD\s+(INDEX|PROJECTION)\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"\w.]+", re.I)


def _flat(text) -> str:
    return " ".join(str(text).split())


def _norm(text) -> str:
    return re.sub(r"\s+", "", str(text).replace('"', "")).lower()


def fix_variant(f: dict) -> dict | None:
    variants = [v for v in f.get("variants") or [] if isinstance(v, dict)]
    return next((v for v in variants if v.get("verdict") == "win"), variants[0] if variants else None)


def fix_of(f: dict, engine: str = "") -> dict | None:
    """{key, label, text} of a finding's fix, or None when it is not written down well enough to compare."""
    v = fix_variant(f)
    if v is None:
        return None
    engine = engine or str(f.get("engine") or "")
    kind = str(v.get("kind") or "")
    setup = [s for s in v.get("setup_sql") or [] if isinstance(s, str) and s.strip()]
    if kind in INDEX_KINDS:
        ix = v.get("new_index") if isinstance(v.get("new_index"), dict) else new_index(setup)
        if ix and ix.get("columns"):
            table = str(ix.get("table") or "").replace('"', "").rsplit(".", 1)[-1]
            key = "|".join(("index", engine, table.lower(), _norm(ix.get("method") or "btree"),
                            ",".join(_norm(c) for c in ix["columns"]), ",".join(sorted(_norm(c) for c in ix.get("include") or [])),
                            _norm(ix.get("where") or ""), "unique" if ix.get("unique") else ""))
            stmt = next((s for s in setup if re.search(r"\bCREATE\s+(UNIQUE\s+)?INDEX\b", s, re.I)), "")
            return {"key": key, "label": "Unique index" if ix.get("unique") else "Index", "table": table,
                    # one index whatever its INCLUDE, method or name: two findings proposing it are one fix in every total
                    "index": "|".join(("index", engine, table.lower(), ",".join(_norm(c) for c in ix["columns"]))),
                    "text": _flat(stmt) or f"CREATE INDEX ON {table} ({', '.join(map(str, ix['columns']))})"}
    if kind in ORDER_KINDS:
        order = [_flat(c) for c in v.get("new_order_by") or [] if str(c).strip()]
        tables = [t for t in f.get("tables") or [] if isinstance(t, str)]
        if order and len(tables) == 1:
            return {"key": f"order|{engine}|{tables[0].lower()}|{','.join(c.lower() for c in order)}", "label": "New sorting key",
                    "table": tables[0], "text": f"ORDER BY ({', '.join(order)}) on {tables[0]}"}
        return None
    if kind in LAYOUT_KINDS or kind in INDEX_KINDS:
        norm = [_NAME.sub(lambda m: "ADD " + m.group(1), _flat(s)).lower() for s in setup
                if not re.match(r"(?i)\s*alter\s+table\s+\S+\s+materialize\s+", s)]
        if not norm:
            return None
        return {"key": f"layout|{engine}|{kind}|{' ; '.join(norm)}", "label": kind.replace("_", " ").capitalize(), "table": "",
                "text": "; ".join(_flat(s) for s in setup)[:400]}
    sql = v.get("sql") if isinstance(v.get("sql"), str) else ""
    if sql.strip():
        return {"key": f"rewrite|{engine}|{_flat(sql)}", "label": "Same rewrite", "table": "", "text": _flat(sql)[:400]}
    return None


def is_trade_off(f: dict) -> bool:
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
    return o.get("reason") in TRADE_OFF_REASONS or ev.get("trade_off") is True


WRITE_COST_UNKNOWN_REASONS = {"insert_cost_not_measured"}

# Faster only by sending many more calls at once (calls in a loop, a bounded gather): suggested with its bound, never proven.
SUGGESTED_REASONS = {"calls.fix_raises_concurrency"}


def suggested_words(o: dict) -> str:
    """"time 611 \u2192 215 ms \u00b7 in flight 1 \u2192 8 \u00b7 connections 2 \u2192 15 \u00b7 bound 8" from a suggested outcome's evidence."""
    ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}

    def n(v):
        return f"{v:,.0f}" if isinstance(v, (int, float)) else "?"
    ms = ev.get("loop_ms") if isinstance(ev.get("loop_ms"), list) and len(ev["loop_ms"]) == 2 else [None, None]
    parts = [f"time {n(ms[0])} \u2192 {n(ms[1])} ms"]
    for key, word in (("peak_in_flight", "in flight"), ("connections", "connections")):
        pair = (ev.get("costs") or {}).get(key)
        if isinstance(pair, list) and len(pair) == 2:
            parts.append(f"{word} {n(pair[0])} \u2192 {n(pair[1])}")
    if ev.get("bound"):
        parts.append(f"bound {n(ev['bound'])}")
    return " \u00b7 ".join(parts)


def display_state(o) -> str:
    """The outcome's state as drawn: "suggested" for a fix that is faster only by sending many calls at once."""
    o = o if isinstance(o, dict) else {}
    return "suggested" if o.get("reason") in SUGGESTED_REASONS else (o.get("state") or "")
# verified in the sandbox and still not a fix worth doing (worth.py): outcome nothing_to_gain with one of these reasons
VERIFIED_NOT_WORTH = {"negligible_gain": "negligible", "already_indexed": "already_indexed", "same_as_another": "same_fix"}
PROOF_WORDS = {"proven": "Verified win", "suggested": "Faster, can choke the service it calls", "trade_off": "Trade-off", "write_cost_unknown": "Reads less, write cost not measured",
               "negligible": "Low value fix", "already_indexed": "Low value fix: already indexed",
               "same_fix": "Same fix as another finding",
               "blocked": "Needs another fix", "not_judged": "Could not be judged", "nothing_to_gain": "Nothing to gain",
               "unverified": "Not verified"}


def proof_state(f: dict) -> str:
    """proven, trade_off, write_cost_unknown, negligible, already_indexed, same_fix, blocked, not_judged, nothing_to_gain or
    unverified: the one rule every "verified fix" count of the CLI uses (the summary, report.html, the pull-request
    comment). A finding is proven only when the sandbox verified its best variant (status verified) and its own outcome
    says Fixed (or it has none); a trade-off is never proven; reads verified with the insert side not measured is its own
    state, and so is a verified win that is not worth doing (worth.py: negligible at this size, an index the repository
    already has, the same index as another finding's)."""
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    state = o.get("state") if isinstance(o.get("state"), str) else ""
    if o.get("reason") in SUGGESTED_REASONS:
        return "suggested"
    if f.get("status") == "verified":
        if is_trade_off(f):
            return "trade_off"
        if not state or state == "fixed":
            return "proven"
        if o.get("reason") in WRITE_COST_UNKNOWN_REASONS:
            return "write_cost_unknown"
        if state == "nothing_to_gain" and o.get("reason") in VERIFIED_NOT_WORTH:
            return VERIFIED_NOT_WORTH[o["reason"]]
    return state if state in ("blocked", "not_judged", "nothing_to_gain") else "unverified"


def place(f: dict) -> tuple:
    site = f.get("site") if isinstance(f.get("site"), dict) else {}
    file, line = site.get("file") or f.get("file"), site.get("line") if site else f.get("line")
    return (file, line) if file else ("#", f.get("finding") or f.get("id") or id(f))


def summary(findings: list[dict], engine: str = "") -> dict:
    """{fixes, call_sites, findings, shared}: the proven fixes (`proof_state` proven), the distinct call sites they
    were proven at, the proven findings behind them, and each fix proven at two call sites or more
    ({label, text, sites: [(file, line)]}), most call sites first."""
    groups: dict[str, dict] = {}
    for f in findings:
        if proof_state(f) != "proven":
            continue
        fix = fix_of(f, engine)
        key = (fix.get("index") or fix["key"]) if fix else f"#{id(f)}"
        g = groups.setdefault(key, {**(fix or {"label": "", "text": ""}), "sites": [], "n": 0})
        g["n"] += 1
        # the call sites of findings whose index this one's serves too (worth.py `also_serves`): one fix, more sites
        also = [(x.get("file"), x.get("line")) for x in ((f.get("outcome") or {}).get("evidence") or {}).get("also_serves") or []
                if isinstance(x, dict) and x.get("file")]
        for p in [place(f), *also]:
            if p not in g["sites"]:
                g["sites"].append(p)
    shared = sorted((g for g in groups.values() if len(g["sites"]) > 1), key=lambda g: -len(g["sites"]))
    return {"fixes": len(groups), "call_sites": len({p for g in groups.values() for p in g["sites"]}),
            "findings": sum(g["n"] for g in groups.values()), "shared": shared}


def headline(findings: list[dict], suggestions: list[dict] | None = None, engine: str = "") -> dict:
    """The one count of verified fixes every headline shows (report header, budget strip, console): the proven statement
    fixes (summary) plus the index advisor's Fixed suggestions (an index no statement finding proposed: advisor_worth
    counts a twin of a statement finding's index under that finding). {fixes, call_sites, statement_fixes, advisor_fixes,
    sites_of_same_fix}: `sites_of_same_fix`, the call sites counted through a finding whose index another one's serves."""
    fx = summary(findings, engine)
    sites = {p for g in fx["shared"] for p in g["sites"]} if fx["shared"] else set()
    own = {place(f) for f in findings if proof_state(f) == "proven"}
    adv = [s for s in suggestions or [] if isinstance(s, dict) and ((s.get("outcome") or {}).get("state") == "fixed" if isinstance(s.get("outcome"), dict)
                                                                   else s.get("verdict") == "fixed")]
    # an advisor index a proven statement finding already proposes is that fix, counted once
    have = {"|".join(fix["index"].split("|")[2:]) for f in findings if proof_state(f) == "proven"
            for fix in [fix_of(f, engine)] if fix and fix.get("index")}

    def adv_index(s: dict) -> str:
        k = s.get("key") if isinstance(s.get("key"), dict) else s
        cols = [c.get("column") if isinstance(c, dict) else c for c in k.get("columns") or []]
        return f"{str(s.get('table') or k.get('table') or '').replace(chr(34), '').rsplit('.', 1)[-1].lower()}|{','.join(_norm(c) for c in cols)}"
    adv = [s for s in adv if adv_index(s) not in have]
    adv_sites = set()
    for s in adv:
        for x in s.get("serves") or []:
            if isinstance(x, dict) and x.get("file") and x.get("verdict") == "win":
                adv_sites.add((x.get("file"), x.get("line")))
    all_sites = sites | own | adv_sites
    return {"fixes": fx["fixes"] + len(adv), "call_sites": len(all_sites), "statement_fixes": fx["fixes"], "advisor_fixes": len(adv),
            "sites_of_same_fix": len(sites - own)}


def words(fixes: int, sites: int) -> str:
    """'3 fixes · 18 call sites'"""
    return f"{fixes:,} fix{'es' if fixes != 1 else ''} · {sites:,} call site{'s' if sites != 1 else ''}"
