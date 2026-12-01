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
PROOF_WORDS = {"proven": "Verified win", "trade_off": "Trade-off", "write_cost_unknown": "Reads less, write cost not measured",
               "blocked": "Needs another fix", "not_judged": "Could not be judged", "nothing_to_gain": "Nothing to gain",
               "unverified": "Not verified"}


def proof_state(f: dict) -> str:
    """proven, trade_off, write_cost_unknown, blocked, not_judged, nothing_to_gain or unverified: the one rule every
    "verified fix" count of the CLI uses (the summary, report.html, the pull-request comment). A finding is proven only
    when the sandbox verified its best variant (status verified) and its own outcome says Fixed (or it has none); a
    trade-off is never proven; reads verified with the insert side not measured is its own state."""
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    state = o.get("state") if isinstance(o.get("state"), str) else ""
    if f.get("status") == "verified":
        if is_trade_off(f):
            return "trade_off"
        if not state or state == "fixed":
            return "proven"
        if o.get("reason") in WRITE_COST_UNKNOWN_REASONS:
            return "write_cost_unknown"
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
        key = fix["key"] if fix else f"#{id(f)}"
        g = groups.setdefault(key, {**(fix or {"label": "", "text": ""}), "sites": [], "n": 0})
        g["n"] += 1
        if place(f) not in g["sites"]:
            g["sites"].append(place(f))
    shared = sorted((g for g in groups.values() if len(g["sites"]) > 1), key=lambda g: -len(g["sites"]))
    return {"fixes": len(groups), "call_sites": len({p for g in groups.values() for p in g["sites"]}),
            "findings": sum(g["n"] for g in groups.values()), "shared": shared}


def words(fixes: int, sites: int) -> str:
    """'3 fixes · 18 call sites'"""
    return f"{fixes:,} fix{'es' if fixes != 1 else ''} · {sites:,} call site{'s' if sites != 1 else ''}"
