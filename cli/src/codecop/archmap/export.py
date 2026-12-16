"""The map as text: one line per thing (depth `line`), clauses (`clauses`), the code path (`path`); and the audit rows.

Words are SQL words and the product's own names; every line ends in its `path:line`. No paragraphs.
"""

from __future__ import annotations

import json

from .model import Map

DEPTHS = ("line", "clauses", "path")
WORDS = {"from": "FROM", "join": "JOIN", "where": "WHERE", "per": "GROUP BY", "having": "HAVING", "limit": "LIMIT",
         "order": "ORDER BY"}
LINE_WIDTH = 150        # a value's one line at depth `line`; the full text is one level down


def _short(m: Map, tid: str) -> str:
    t = m.things.get(tid)
    return (t["name"] if t and t.get("name") else "") or tid.split("/", 1)[-1]


def _often(m: Map, s: dict) -> str:
    """How often a store is filled, in one short phrase: the distinct frequencies of its writers."""
    seen: dict[str, int] = {}
    for fb in s.get("filled_by") or []:
        key = fb.get("status") or fb.get("how_often") or ""
        seen[key] = seen.get(key, 0) + 1
    return ", ".join(seen)


def _cut(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def clause_text(m: Map, c: dict, width: int = 0) -> str:
    """One clause in SQL words; a nested query (CTE, derived table) in brackets."""
    k = c["c"]
    if k == "measure":
        agg = c.get("agg") if isinstance(c.get("agg"), str) and c.get("found") == "read" else ""
        e = c.get("expr") or ""
        if agg and agg != "expr":
            e = "COUNT(DISTINCT " + e + ")" if agg == "count_distinct" else f"{agg.upper()}({e or '*'})"
        e = e + (f" starting at {c['start']}" if c.get("start") is not None else "")
        e = e + (f" AS {c['as']}" if c.get("as") and (c.get("found") == "read" or c.get("step")) else "")
        return _cut(e, width) if width else e
    if k == "call":
        return f"called as {c['expr']}"
    if k == "step":
        return f"then: {c['says']}"
    if k == "in_code":
        return f"computed in code {c['at']}"
    if k in ("setup", "passthrough"):
        return ""
    if k == "from" and not c.get("store") and not c.get("clauses") and c.get("expr"):
        return f"FROM {c['expr']}"
    if k in ("from", "join"):
        head = WORDS[k] if k == "from" else f"{c.get('kind', 'inner').upper()} JOIN"
        name = c.get("cte") or c.get("as") or ""
        if c.get("clauses"):
            what = f"{name}({clauses_text(m, c['clauses'], width)})"
        else:
            what = name or _short(m, c.get("store", ""))
        return f"{head} {what}" + (f" ON {c['on']}" if c.get("on") and not width else "")
    if k == "helper":
        return f"uses {_short(m, c['unit'])}"
    if k == "lookup":          # a constant table or value of the code, put in
        return f"{c['name']} = {c['expr']}"
    if k == "when" and c.get("then"):
        return f"WHEN {c.get('expr', '')} THEN {c['then']}"
    expr = c.get("expr", "") + (f" ({c['first']} match)" if c.get("first") else "")
    return f"{WORDS.get(k, k.upper())} {_cut(expr, width) if width else expr}"


def clauses_text(m: Map, cl: list[dict], width: int = 0) -> str:
    """Clauses in SQL order: measures, FROM and JOINs, WHERE (AND), GROUP BY (commas), HAVING, LIMIT, helpers."""
    out = [clause_text(m, c, width) for c in cl if c["c"] in ("measure", "from", "join")]
    where = [(_cut(c["expr"], width) if width else c["expr"]) + (f" ({c['first']} match)" if c.get("first") else "")
             for c in cl if c["c"] == "where"]
    if where:
        out.append("WHERE " + " AND ".join(where))
    per = [c["expr"] for c in cl if c["c"] == "per"]
    if per:
        out.append("GROUP BY " + ", ".join(per))
    out += [clause_text(m, c, width) for c in cl if c["c"] in ("having", "order", "limit", "offset", "helper", "step", "in_code", "call")]
    return " ".join(x for x in out if x)


def cond_text(c: dict) -> str:
    text = ("unless " + c["unless"]) if "unless" in c else ("when " + c["when"])
    return text + (f" (default {c['default']})" if c.get("default") else "")


def when_text(when: list[dict]) -> str:
    """The branches a call sits in that the map could not settle: `when this.mode === 'x' (file:line)`."""
    return "; ".join(f"when {w['if']}{'' if w['holds'] else ' is false'} ({w['at']})" for w in when)


def record_text(m: Map, r: dict, width: int = 60) -> str:
    """The one generated line of a record."""
    cl = r.get("clauses") or []
    exits = all(x["then"].split(" ")[0] in ("return", "raise", "throw") for x in r.get("rows") or [])
    if r["form"] == "decision" and r.get("rows") and not (exits and any(c["c"] not in ("setup", "passthrough", "lookup") for c in cl)):
        rows = "; ".join(f"{' AND '.join(x['when'])} -> {x['then']}" for x in r["rows"])
        return _cut(f"CASE {rows}" + (f"; else {r['default']['then']}" if r.get("default") else ""), width * 2)
    if any(c.get("step") for c in cl) and (sum(1 for c in cl if c["c"] == "measure") > 1 or any(c["c"] == "when" for c in cl)):
        # worked out in code over several steps: the steps in order, each in SQL words
        steps: dict[str, list[dict]] = {}
        for c in cl:
            steps.setdefault(c.get("step") or "", []).append(c)
        return " ; ".join(x.strip() for x in (" ".join(clause_text(m, c, width) for c in g if c["c"] == "when") + " " + clauses_text(m, g, width)
                                              for g in steps.values()) if x.strip())
    head = r.get("formula", "") if r["form"] == "money" else ""
    return " ".join(x for x in (head, clauses_text(m, cl, width)) if x)


def _freshness(m: Map, r: dict) -> str:
    a = r.get("as_of")
    if not a:
        return ""
    bits = []
    for x in a["refreshed"]:
        if x.get("status"):
            bits.append(x["status"])
            continue
        cond = "; ".join(cond_text(c) for c in x.get("conditions") or [])
        bits.append(f"{x['how_often']} ({_short(m, x['by'])}{', ' + cond if cond else ''})")
    return "as of last refresh: " + " | ".join(bits)


def _row(*cols: str) -> str:
    return "  ".join(c for c in cols if c)


def _names(m: Map, ids: list[str], most: int = 3) -> str:
    names = sorted(_short(m, i) for i in ids)
    return ", ".join(names[:most]) + (f" +{len(names) - most}" if len(names) > most else "")


def _filled(m: Map, s: dict) -> list[tuple[str, str]]:
    """One line per writing statement and trigger: (text, at); the entry points that reach it are listed together."""
    groups: dict[tuple, list[str]] = {}
    for fb in s.get("filled_by") or []:
        if fb.get("status"):
            groups.setdefault((fb["status"], "", "", ""), [])
            continue
        cond = "; ".join(cond_text(c) for c in fb.get("conditions") or [])
        groups.setdefault((fb.get("how", ""), fb["how_often"], cond, fb.get("at", "")), []).append(fb["by"])
    out = []
    for (how, often, cond, where), who in groups.items():
        if not who:
            out.append((how, ""))
            continue
        out.append((f"{how} by {_names(m, who)}, {often}" + (f", {cond}" if cond else ""), where))
    return out


def by_value(m: Map) -> dict[str, dict]:
    return {r["of"]: r for r in m.records if r.get("of")}


def lines(m: Map, depth: str = "line", only: set[str] | None = None) -> list[str]:
    """The export as lines. `only`: ids of the things to show (the `value`, `store`, `entry` commands)."""
    recs = by_value(m)
    keep = (lambda t: t["id"] in only) if only is not None else (lambda t: True)
    readers: dict[str, set[str]] = {}
    writers: dict[str, set[str]] = {}
    for l in m.links:
        if l["type"] == "reads":
            readers.setdefault(l["to"], set()).add(l["from"])
        elif l["type"] == "writes":
            writers.setdefault(l["to"], set()).add(l["from"])
    c = m.counts()
    out = [] if only is not None else [
        f"{m.repo}@{m.commit[:7]}  {c.get('entry', 0)} entry points  {c.get('store', 0)} stores  {c.get('value', 0)} values  {c['links']} links"]
    entries = [t for t in m.of_type("entry") if keep(t)]
    if entries:
        out.append("## Entry points")
    for e in sorted(entries, key=lambda t: (t["kind"], t["name"])):
        trig = e["trigger"]
        when = trig.get("schedule") or (f"started at {trig['at']}" + (f" when {trig['when']}" if trig.get("when") else "")
                                        if e["kind"] == "process" else "")
        reads = ", ".join(sorted(_short(m, x) for x in e["reads"]))
        writes = ", ".join(sorted({_short(m, x.get("writes", "")) for x in e["effects"] if x.get("writes")}))
        calls = ", ".join(sorted({_short(m, x["calls"]) for x in e["effects"] if x.get("calls")}))
        out.append(_row(e["kind"], e["name"], when, f"reads {reads}" if reads else "", f"writes {writes}" if writes else "",
                        f"calls {calls}" if calls else "", f"{len(e['logic'])} values" if e["logic"] else "", e["at"]))
        for l in m.links:       # a call only one of the page's modes makes: the condition, at its line
            if l["type"] == "calls" and l["from"] == e["id"] and l.get("when"):
                out.append(_row("   one of: " + (l.get("op") or _short(m, l["to"])), when_text(l["when"])))
        if depth in ("clauses", "path"):
            if trig.get("setting"):
                out.append(_row("   schedule from setting", trig["setting"], trig.get("default_at", "")))
            if trig.get("schedule_at"):
                out.append(_row("   schedule", trig["schedule"], trig["schedule_at"]))
            for v in e["logic"]:
                r = recs.get(v)
                if r:
                    out.append(_row("   " + _short(m, v), "=", record_text(m, r), m.things[v]["at"]))
            b = e.get("behaviour") if isinstance(e.get("behaviour"), dict) else None
            if b and b.get("clauses"):      # written back by a merged change's logic change (change.py write_back)
                out.append(_row("   behaviour", f"as of {str(b.get('commit') or '')[:7]}", b.get("from") or "logic change"))
                for c in b["clauses"]:
                    out.append(_row(f"      {c.get('part')}", c.get("says") or "", c.get("at") or ""))
        if depth == "path":
            for l in m.links:
                if l["from"] == e["id"]:
                    via = " > ".join(_short(m, u) for u in reversed(l.get("through") or []))
                    out.append(_row("   " + l["type"], _short(m, l["to"]), ",".join(l.get("columns") or [])[:60],
                                    f"via {via}" if via else "", l["at"]))
    stores = [t for t in m.of_type("store") if keep(t)]
    if stores:
        out.append("## Stores")
    for s in sorted(stores, key=lambda t: t["name"].lower()):
        frm = ", ".join(_short(m, x) for x in s.get("from") or [])
        often = _often(m, s)
        out.append(_row(s["name"], s["kind"], f"from {frm}" if frm else "",
                        f"written by {len(writers.get(s['id'], ()))}", f"read by {len(readers.get(s['id'], ()))}",
                        f"filled {often}" if often and s["kind"] != "table" else "", s.get("at") or "definition not found"))
        if depth in ("clauses", "path"):
            for text, where in _filled(m, s):
                out.append(_row("   filled", text, where))
            for v in s.get("query") or []:
                r = recs.get(v)
                if r:
                    out.append(_row("   " + _short(m, v), "=", record_text(m, r), m.things[v]["at"]))
        if depth == "path":
            for who in sorted(readers.get(s["id"], ())):
                out.append(_row("   read by", _short(m, who)))
    values = [t for t in m.of_type("value") if keep(t)]
    if values:
        out.append("## Values")
    for v in sorted(values, key=lambda t: t["at"]):
        r = recs.get(v["id"])
        if not r:
            continue
        text = record_text(m, r)
        if r.get("as_of"):
            text += f"  as of last refresh of {_short(m, r['as_of']['store'])}"
        out.append(_row(v["name"], "=", _cut(text, LINE_WIDTH) if depth == "line" else text, v["at"]))
        if depth in ("clauses", "path"):
            for c in r.get("clauses") or []:
                text = clause_text(m, {**c, "clauses": None}) if c.get("clauses") else clause_text(m, c)
                if not text:
                    continue
                out.append(_row("   " + text, c["at"] + (f"  {c.get('found')}" if depth == "path" else "")))
                for x in c.get("clauses") or []:
                    out.append(_row("      " + clause_text(m, x), x["at"]))
            for row in r.get("rows") or []:
                out.append(_row("   " + ("WHEN " + " AND ".join(row["when"]) + " THEN " if row["when"] else "ELSE ") + row["then"], row["at"]))
            for l in m.links:                     # the same formula worked out elsewhere (pairs.py)
                if l["type"] == "same_value" and v["id"] in (l["from"], l["to"]):
                    other = l["to"] if l["from"] == v["id"] else l["from"]
                    out.append(_row("   same value as " + _short(m, other), "; ".join(l.get("differs") or []) or "same formula",
                                    m.things.get(other, {}).get("at", "")))
            for x in r.get("via") or []:          # the value as a caller sees it: what the caller adds
                out.append(_row("   via " + _short(m, x["by"]), x["at"]))
                for c in x["clauses"]:
                    if clause_text(m, {**c, "clauses": None}):
                        out.append(_row("      " + clause_text(m, {**c, "clauses": None} if c.get("clauses") else c), c["at"]))
                    for y in c.get("clauses") or []:
                        out.append(_row("         " + clause_text(m, y), y["at"]))
            if r.get("default"):
                out.append(_row("   ELSE " + r["default"]["then"], r["default"]["at"]))
            for x in (r.get("as_of") or {}).get("refreshed") or []:
                if x.get("status"):
                    out.append("   refresh: " + x["status"])
                    continue
                cond = "; ".join(cond_text(c) + " " + c["at"] for c in x.get("conditions") or [])
                out.append(_row("   refreshed", x["how_often"], "by " + _short(m, x["by"]), cond, x["at"]))
    if only is None:
        chains = chain_lines(m, readers)
        if chains:
            out.append("## Chains")
            out.extend(chains)
        from .join import lines_across      # links across repositories, hand-offs, who writes and reads, questions
        out.extend(lines_across(m, depth))
        if m.product.get("loose_ends"):     # loose.py: what the connected code leaves open, most entry points first
            out.append("## Loose ends")
            out.extend(_row(q["ask"], q.get("at") or "") for q in m.product["loose_ends"])
        if (m.product.get("coverage") or {}).get("version"):      # coverage.py: read N of M per repository
            from .coverage import lines_md, table
            out.extend(lines_md(m.product["coverage"]) if depth == "path" else ["## Coverage"] + table(m.product["coverage"]))
        if depth == "path" and m.not_read:
            out.append("## Not read")
            out.extend(_row(n["what"], n.get("name", "") or n.get("expr", ""), n.get("at", "")) for n in m.not_read)
    return out


def chain_lines(m: Map, readers: dict[str, set[str]]) -> list[str]:
    """Derived stores (a view, or a store a scheduled writer fills from other stores): the stores read > what fills it,
    how often > the store > who reads it."""
    out = []
    for s in sorted(m.of_type("store"), key=lambda t: t["name"].lower()):
        sched = [fb for fb in s.get("filled_by") or [] if fb.get("by") and m.things[fb["by"]].get("kind") == "job" and (m.things[fb["by"]].get("trigger") or {}).get("schedule") and fb.get("from")]
        src = set(s.get("from") or []) if s["kind"] != "table" else {x for fb in sched for x in fb["from"]}
        if not src:
            continue
        fills: dict[str, list[str]] = {}
        for fb in s.get("filled_by") or []:
            if fb.get("by"):
                fills.setdefault(fb["how_often"], []).append(fb["by"])
        fill = " | ".join(f"{often} ({_names(m, list(dict.fromkeys(who)), 2)})" for often, who in fills.items()) or "writer unknown"
        out.append(" > ".join((", ".join(sorted(_short(m, x) for x in src)), fill, s["name"],
                               _names(m, list(readers.get(s["id"], ())), 3) or "not read")))
    return out


def audit_rows(m: Map) -> list[dict]:
    """One claim per row, without how it was found: for a blind audit."""
    rows: list[dict] = []

    def add(kind: str, claim: str, where: str, about: str):
        rows.append({"id": f"c{len(rows) + 1:04d}", "kind": kind, "claim": claim, "at": where, "about": about})

    for e in m.of_type("entry"):
        t = e["trigger"]
        add("entry", f"{e['kind']} {e['name']}" + (f" runs on schedule {t['schedule']}" if t.get("schedule") else ""), e["at"], e["id"])
    for s in m.of_type("store"):
        add("store", f"{s['kind']} {s['name']}" + (f" with columns {', '.join(s['columns'][:12])}" if s.get("columns") else ""),
            s.get("at") or "", s["id"])
        for fb in s.get("filled_by") or []:
            if fb.get("by"):
                cond = "; ".join(cond_text(c) for c in fb.get("conditions") or [])
                add("filled_by", f"{s['name']} is filled ({fb.get('how')}) by {_short(m, fb['by'])}, {fb['how_often']}"
                    + (f", {cond}" if cond else ""), fb.get("at", ""), s["id"])
    for l in m.links:
        if l["type"] in ("reads", "writes"):
            cols = f" ({', '.join(l['columns'][:8])})" if l.get("columns") else ""
            add(l["type"], f"{_short(m, l['from'])} {l['type']} {_short(m, l['to'])}{cols}" + (f" [{l['how']}]" if l.get("how") else ""),
                l["at"], l["from"])
        elif l["type"] == "calls":
            add("calls", f"{_short(m, l['from'])} calls {l.get('op') or _short(m, l['to'])}"
                + (f" only {when_text(l['when'])}" if l.get("when") else ""), l["at"], l["from"])
    for r in m.records:
        if not r.get("of"):
            continue        # a hand-off record: its rows come with the links across repositories, below
        name = _short(m, r["of"])
        for c in (r.get("clauses") or []) + [c for x in r.get("via") or [] for c in x["clauses"]]:
            text = clause_text(m, c)
            if text and c["c"] != "in_code":
                kind = "clause" if c.get("found") != "read" else ("sentence" if c["c"] == "step" else "in_code_clause")
                add(kind, f"{name}: {text}", c["at"], r["of"])
        for row in r.get("rows") or []:
            add("decision_row", f"{name}: " + (f"WHEN {' AND '.join(row['when'])} THEN " if row["when"] else "ELSE ") + row["then"],
                row["at"], r["of"])
        if r["form"] == "money" and r.get("formula"):
            add("formula", f"{name} = {r['formula']}", r["at"], r["of"])
        if r.get("as_of"):
            add("as_of", f"{name}: {_freshness(m, r)}", (r["as_of"]["refreshed"][0].get("at") or ""), r["of"])
    from .join import audit_rows as across
    across(m, add)
    return rows


def render(m: Map, depth: str = "line", fmt: str = "md") -> str:
    if fmt == "json":
        return json.dumps(m.to_dict(), indent=1, ensure_ascii=False)
    if fmt == "audit":
        return "\n".join(json.dumps(r, ensure_ascii=False) for r in audit_rows(m))
    return "\n".join(lines(m, depth))
