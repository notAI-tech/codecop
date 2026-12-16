"""A value in plain words: one sentence, the rule as a few plain clauses, and what differs between the places that work
out the same value. Stored on the value's record as `summary`, every part citing the clauses it came from.

    summary = {"says": sentence, "cites": [at, ...], "plain": [[label, text, at], ...],
               "aspects": [{"name", "has": yes|no|differs|unknown, "note", "cites": [at, ...]}], "differs": sentence,
               "found": "parsed" | "read", "model", "check"}

Parsed (`apply`, no model, every build): a value read from a statement or a page formula is put in words from its
clauses only: the aggregate ("Total of amount"), the stores, the conditions that are a plain comparison (the rest are
counted, never worded), the grouping. Places that work out the same value (same_value pairs by name, or with no
difference) are compared clause by clause: each clause not held by every place is one aspect, yes or no per place.
Nothing is said that a clause does not hold; a record too thin for a sentence gets none.

Read (`run`, a model, `--agent` only): for values worked out in code, where step lists are long. One call per group of
places: the model sees only the records (each clause numbered), and answers one sentence per place, a few aspects of the
rule with yes / no / differs per place, and the one difference that matters. Kept only when it passes: every cited
number is a clause of that place, a "yes" or "differs" cites at least one, and the words hold no code (no identifiers,
paths, brackets). The answers are stored by the text asked, so a rebuild asks nothing again.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path

from .. import budget, verdicts
from ..agent import AgentError
from .export import clause_text
from .model import Map

STEP = "arch_summary"
VERSION = "1"

MAX_CLAUSES = 110       # clauses of one place given to the model (top level first)
PARAM = re.compile(r"^(?:CAST\()?\s*(?:\$\d+|%s|%\(\w+\)s|\?|:\w+|@\w+|\{\w*\})(?:\s+AS\s+\w+\))?$", re.I)
IDENT = r"[A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)*"
WRAP = re.compile(r"^(?:COALESCE|IFNULL|NULLIF|TOFLOAT64|TOINT64|TOUINT64|TOFLOAT32|TODECIMAL\d*)\((.+),\s*[^,()]+\)$|^(?:TOFLOAT64|TOINT64|TOUINT64|ANY|ANYLAST)\((.+)\)$", re.I)
AGGS = [(r"COUNT\(\s*DISTINCT\s+(.+)\)", "Number of distinct {}"), (r"(?:UNIQ\w*|COUNTDISTINCT)\((.+)\)", "Number of distinct {}"),
        (r"COUNT\(\s*(?:\*|1)?\s*\)", "Number of rows"), (r"COUNT\((.+)\)", "Number of rows with {}"),
        (r"SUM\((.+)\)", "Total of {}"), (r"AVG\((.+)\)", "Average of {}"), (r"MIN\((.+)\)", "Smallest {}"), (r"MAX\((.+)\)", "Largest {}")]
THIN = re.compile(r"(?:clauses?|values?|records?|routes?) (?:given |shown |above )?(?:do|does|did) not|not shown|cannot be (?:confirmed|determined|told)|no clear|unclear|not (?:enough|settled)", re.I)
CODE = re.compile(r"[_{}\[\]=<>\\]|\w\(|\(\)|::|\.(?:py|go|rs|ts|js|java|sql)\b|\b[a-z]+[A-Z]\w*")


def words(name: str) -> str:
    """An identifier as words: `cost_usd` -> cost usd, `orderTotal` -> order total, `orders.amount` -> amount."""
    leaf = str(name or "").strip().strip("\"`'").split(".")[-1]
    leaf = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", leaf)
    return re.sub(r"[_\s]+", " ", leaf).strip().lower()


def _simple(expr: str) -> str:
    """Arithmetic over names and numbers in words, or "" when the expression is more than that."""
    e = str(expr or "").strip()
    if not e or len(e) > 70 or re.search(r"[A-Za-z_]\w*\s*\(|['\"]|\bCASE\b|\bAS\b", e):
        return ""
    if "".join(re.findall(rf"{IDENT}|\d+(?:\.\d+)?|[\s*+\-/()]", e)) != e:      # token by token: never a nested repeat
        return ""
    e = re.sub(IDENT, lambda mm: words(mm.group(0)), e)
    return re.sub(r"\s+", " ", e.replace("*", " × ").replace("/", " ÷ ")).strip()


def _unparen(e: str) -> str:
    e = e.strip()
    while e.startswith("(") and e.endswith(")"):
        depth = 0
        for i, ch in enumerate(e):
            depth += ch == "("
            depth -= ch == ")"
            if depth == 0 and i < len(e) - 1:
                return e        # the first bracket closes before the end: not one pair around everything
        e = e[1:-1].strip()
    return e


def _terms(e: str) -> list[str]:
    out, depth, cur = [], 0, ""
    for ch in e:
        depth += ch == "("
        depth -= ch == ")"
        if ch == "+" and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    return [t.strip() for t in out + [cur]]


def measure(expr: str, top: bool = True) -> str:
    """`SUM(o.amount)` -> Total of amount; "" when the expression is not a plain aggregate or arithmetic."""
    e = _unparen(str(expr or ""))
    rounded = ""
    mm = re.fullmatch(r"ROUND\((.+),\s*(\d+)\)", e, re.I)
    if mm:
        e, rounded = _unparen(mm.group(1)), f", rounded to {mm.group(2)} places"
    for _ in range(3):
        mm = WRAP.fullmatch(e)
        if not mm:
            break
        e = _unparen(mm.group(1) or mm.group(2))
    parts = _terms(e)
    if top and len(parts) > 1:          # a sum of terms: each an aggregate, a name or a number
        said = [t if re.fullmatch(r"\d+(?:\.\d+)?", _unparen(t)) and not t.startswith("(") else
                _unparen(t) if re.fullmatch(r"\d+(?:\.\d+)?", _unparen(t)) else (measure(t, False) or _simple(t)) for t in parts]
        if all(said):
            text = " + ".join(x[:1].lower() + x[1:] for x in said)
            return text[:1].upper() + text[1:] + rounded
        return ""
    for rx, text in AGGS:
        mm = re.fullmatch(rx, e, re.I)
        if mm:
            inner = _simple(mm.group(1)) if mm.groups() else ""
            if mm.groups() and not inner:
                return ""
            return text.format(inner) + rounded
    plain = _simple(e)
    return (plain[0].upper() + plain[1:] + rounded) if plain and re.search(r"[×÷+\-]", plain) else ""


def condition(expr: str) -> tuple[str, str]:
    """A filter in words and its kind: ("status is paid", "is") / ("tenant id", "by": compared with a value given at
    run time, which may be one value or a range) / ("", "") when not plain."""
    e = str(expr or "").strip()
    mm = re.fullmatch(rf"({IDENT})\s*=\s*(.+)", e)
    if mm and PARAM.fullmatch(mm.group(2).strip()):
        return words(mm.group(1)), "by"
    mm = re.fullmatch(rf"({IDENT})\s*(=|<>|!=)\s*('[^']*'|\d+(?:\.\d+)?|TRUE|FALSE)", e, re.I)
    if mm:
        return f"{words(mm.group(1))} {'is' if mm.group(2) == '=' else 'is not'} {mm.group(3).strip(chr(39)) or 'empty'}", "is"
    mm = re.fullmatch(rf"({IDENT})\s+(NOT\s+)?IN\s*\(((?:\s*'[^']*'\s*,?){{1,4}})\)", e, re.I)
    if mm:
        lits = re.findall(r"'([^']*)'", mm.group(3))
        return f"{words(mm.group(1))} is {'not ' if mm.group(2) else ''}one of {', '.join(lits)}", "is"
    mm = re.fullmatch(rf"({IDENT})\s+IS\s+(NOT\s+)?NULL", e, re.I)
    if mm:
        return f"{words(mm.group(1))} is {'set' if mm.group(2) else 'not set'}", "is"
    return "", ""


def _walk(cl: list[dict] | None):
    for c in cl or []:
        yield c
        yield from _walk(c.get("clauses"))


def sentence(m: Map, r: dict) -> dict | None:
    """The parsed summary of one record, or None when its clauses do not support a sentence."""
    cl = [c for c in _walk(r.get("clauses")) if c.get("found") != "read"]
    if any(c.get("found") == "read" or c.get("c") in ("step", "in_code") for c in _walk(r.get("clauses"))):
        return None         # worked out in code: the model's turn (run), never a guess here
    plain: list[list] = []
    cites: list[str] = []

    def cite(c: dict) -> str:
        a = c.get("at") or ""
        if a and a not in cites:
            cites.append(a)
        return a
    head = ""
    if r.get("rows"):                                   # a decision: which outcome, when
        rows = r["rows"]
        outs = [str(x.get("then") or "") for x in rows] + ([str(r["default"].get("then") or "")] if r.get("default") else [])
        names = list(dict.fromkeys(words(n) for x in rows for w in x.get("when") or [] for n in re.findall(IDENT, str(w))[:1]))
        head = f"One of {len(outs)} outcomes" + (f", decided by {', '.join(names[:3])}" if names else "")
        for x in rows[:6]:
            plain.append(["when", " and ".join(condition(w)[0] or str(w) for w in x.get("when") or []) + "  →  " + str(x.get("then") or ""), cite(x)])
        if r.get("default"):
            plain.append(["otherwise", str(r["default"].get("then") or ""), cite(r["default"])])
    elif r.get("formula"):                              # a formula with named inputs (a page's own arithmetic)
        from .pairs import formula_of
        head = measure(formula_of(r))
        ins = [i for i in r.get("inputs") or [] if isinstance(i, dict)]
        if not head:
            return None         # a formula that is not plain arithmetic: no sentence rather than a vague one
        plain.append(["formula", head or str(r["formula"]), cite(r)])
        for i in ins[:5]:
            src = re.split(r"\s+WHERE\s+", str(i.get("from") or ""))[0]
            plain.append(["goes in", words(i.get("name")) + (": " + (measure(re.sub(r"\s+over\s+.*$", "", src)) or src)[:90] if src and src != i.get("name") else ""), cite(i)])
    else:
        ms = [c for c in cl if c.get("c") == "measure"]
        if ms:
            head = measure(ms[-1].get("expr") or "")
            plain.append(["works out", head or str(ms[-1].get("expr") or "")[:120], cite(ms[-1])])
    stores = []
    for c in cl:
        if c.get("c") in ("from", "join") and c.get("store"):
            name = (m.things.get(c["store"]) or {}).get("name") or c["store"].split("/")[-1]
            if name and name not in stores and not re.fullmatch(r"__\w+__", name):      # not a query's own placeholder
                stores.append(name)
                if len(stores) <= 3:
                    cite(c)
    if not stores and (not head or (not r.get("formula") and not r.get("rows") and not re.match(r"Total|Number|Average|Smallest|Largest", head))):
        return None         # nothing says what it is worked out from
    if stores:
        plain.append(["from", ", ".join(stores[:4]) + (f" and {len(stores) - 4} more" if len(stores) > 4 else ""), ""])
    said, ones, more, period = [], [], 0, False
    for c in cl:
        if c.get("c") != "where":
            continue
        text, kind = condition(c.get("expr") or "")
        if c.get("time"):
            period = True
            plain.append(["only", "in the chosen period", cite(c)])
        elif kind == "by":
            ones.append(text)
            plain.append(["only", "filtered by " + text, c.get("at") or ""])
        elif kind == "is" and len(said) < 2:
            said.append(text)
            plain.append(["only", "where " + text, cite(c)])
        else:
            more += 1
            if text:
                plain.append(["only", "where " + text, c.get("at") or "-"])
    if more and not any(x[0] == "only" and x[1].startswith("where ") and x[2] == "" for x in plain):
        plain.append(["only", "further conditions", ""])
    per = [words(c.get("expr")) for c in cl if c.get("c") == "per" and re.fullmatch(IDENT, str(c.get("expr") or "").strip())]
    per = list(dict.fromkeys(per))
    if per:
        plain.append(["per", ", ".join(per[:4]), next((cite(c) for c in cl if c.get("c") == "per"), "")])
    text = head or "Worked out"
    if stores:
        text += " from " + " and ".join(stores[:2]) + (f" and {len(stores) - 2} more" if len(stores) > 2 else "")
    ones = list(dict.fromkeys(ones))
    cond = (["filtered by " + " and ".join(ones[:3])] if ones else []) + (["in the chosen period"] if period else []) + \
        (["where " + " and ".join(said)] if said else [])
    if more:
        cond.append("with further conditions" if cond else "with conditions")
    bits = [text] + cond + (["per " + " and ".join(per[:3])] if per else [])
    return {"says": re.sub(r"\s+", " ", ", ".join(bits)).strip() + ".", "cites": cites[:6], "plain": plain[:14], "found": "parsed"}


def groups(m: Map) -> list[list[str]]:
    """Places that work out the same value: same_value pairs by name, or with no difference found."""
    adj: dict[str, set[str]] = defaultdict(set)
    for l in m.links:
        if l["type"] == "same_value" and (l.get("by") == "name" or not l.get("differs")):
            adj[l["from"]].add(l["to"])
            adj[l["to"]].add(l["from"])
    seen: set[str] = set()
    out = []
    for v in sorted(adj):
        if v in seen:
            continue
        comp, todo = [], [v]
        while todo:
            x = todo.pop()
            if x not in seen:
                seen.add(x)
                comp.append(x)
                todo += sorted(adj[x])
        out.append(sorted(comp))
    return out


def _repo(vid: str) -> str:
    return vid.split(":", 1)[-1].split("/", 1)[0]


def _clause_words(key: str) -> str:
    kind, _, text = key.partition(": ")
    if kind == "where":
        return "only where " + (condition(text)[0] or text)
    return {"from": "reads ", "per": "per ", "formula": "formula ", "round": "rounding ", "having": "keeps groups where ",
            "limit": "keeps the first ", "order": "ordered by ", "uses": "uses ", "row": "outcome ", "default": "otherwise "}.get(kind, kind + " ") + text


def compare(m: Map, vids: list[str], recs: dict) -> None:
    """Places of one group whose records are all parsed: each clause not held by every place is one aspect."""
    from .define import canon
    cs = {v: canon(m, v, recs) for v in vids}
    if any(c is None or c["in_code"] for c in cs.values()) or any(recs[v].get("summary", {}).get("found") == "read" for v in vids):
        return
    def same_params(k: str) -> str:
        return re.sub(r"\$\d+|%\(\w+\)s|%s|(?<![\w:]):\w+|@\w+|\{\w*\}", "?", k)
    for c in cs.values():       # compared with every parameter written one way
        c["cites"] = {same_params(k): a for k, a in c["cites"].items()}
        c["clauses"] = [same_params(k) for k in c["clauses"]]
    sets = {v: set(c["clauses"]) for v, c in cs.items()}
    odd = sorted(set().union(*sets.values()) - set.intersection(*sets.values()), key=lambda k: (k.split(":")[0] != "where", k))
    if not odd:
        return
    kinds: dict[str, int] = defaultdict(int)
    for k in odd:
        kinds[k.split(":")[0]] += 1
    said = ["their conditions"] if kinds.get("where") else []       # not counted: one clause can hold several
    said += [w for k, w in (("from", "the tables read"), ("formula", "the formula"), ("round", "the rounding"), ("per", "the grouping"),
                            ("row", "the outcomes"), ("default", "the outcomes"), ("having", "which groups are kept"),
                            ("limit", "how many rows are kept")) if kinds.get(k) and w not in said]
    differs = "The places differ in " + (", ".join(said[:-1]) + " and " + said[-1] if len(said) > 1 else (said or ["how it is worked out"])[0]) + "."
    plain_one = next((k for k in odd if k.startswith("where: ") and condition(k[7:])[1] == "is"), "")
    holders = sorted({_repo(v) for v in vids if plain_one in sets[v]}) if plain_one else []
    if plain_one and len(holders) == 1 and len({_repo(v) for v in vids}) > 1:
        differs += f" Only {holders[0]} requires that {condition(plain_one[7:])[0]}."
    for v in vids:
        s = recs[v].setdefault("summary", {"says": "", "cites": [], "plain": [], "found": "parsed"})
        s["differs"] = differs
        s["aspects"] = [{"name": _clause_words(k)[:80], "has": "yes" if k in sets[v] else "no",
                         "cites": [cs[v]["cites"][k]] if k in sets[v] and cs[v]["cites"].get(k) else []} for k in odd[:10]]


def apply(m: Map) -> dict:
    """Parsed summaries for every record that has none from a model; returns counts."""
    recs = {r["of"]: r for r in m.records if r.get("of")}
    stats = {"sentences": 0, "none": 0, "groups_compared": 0}
    for r in recs.values():
        if (r.get("summary") or {}).get("found") == "read":
            continue
        s = sentence(m, r)
        if s:
            r["summary"] = s
            stats["sentences"] += 1
        else:
            r.pop("summary", None)
            stats["none"] += 1
    for g in groups(m):
        g = [v for v in g if v in recs]
        if len(g) > 1:
            compare(m, g, recs)
            stats["groups_compared"] += any((recs[v].get("summary") or {}).get("aspects") for v in g)
    return stats


# ---- values worked out in code: a model puts the records in words, and each answer is checked ---------------------------------

PROMPT = """You explain how software works out one business value, for a reader who does not read code.
Below are the PLACES that work out the same value, each as a list of numbered clauses taken from its code (SQL words,
conditions, steps). Use ONLY these clauses; do not guess what a name means beyond what the clauses show.

Answer in JSON:
- places: for each place, `sentence`: ONE plain sentence (at most 24 words) saying how the value is worked out there:
  what goes in and what is applied. No function names, no file names, no code, no brackets or underscores.
  `cites`: the numbers of the clauses the sentence rests on (2 to 6).
- aspects: 3 to 8 rows that let a product person compare the places: each a part of the rule that matters to the result
  (for money: what is charged, fees, discounts, multipliers, tiers, caps, rounding, what happens when a price is missing).
  `name`: 2 to 5 plain words. For each place a cell: `has` = "yes" (the clauses show it), "no" (the place's clauses
  were all given and none shows it), "differs" (it does it another way) or "unknown" (the clauses do not settle it;
  use this when the place's list says it was cut). `note`: at most 8 plain words, optional. `cites`: clause numbers of
  that place; required for "yes" and "differs".
- difference: ONE plain sentence (at most 30 words) with the difference between the places that matters most to the
  result, naming places by their repository. "" when the places do the same or there is one place.
"""
SCHEMA = {"type": "object", "properties": {
    "places": {"type": "array", "items": {"type": "object", "properties": {
        "place": {"type": "string"}, "sentence": {"type": "string"}, "cites": {"type": "array", "items": {"type": "string"}}},
        "required": ["place", "sentence", "cites"]}},
    "aspects": {"type": "array", "items": {"type": "object", "properties": {
        "name": {"type": "string"}, "cells": {"type": "array", "items": {"type": "object", "properties": {
            "place": {"type": "string"}, "has": {"type": "string"}, "note": {"type": "string"},
            "cites": {"type": "array", "items": {"type": "string"}}}, "required": ["place", "has"]}}},
        "required": ["name", "cells"]}},
    "difference": {"type": "string"}}, "required": ["places", "aspects", "difference"]}


def is_plain(text: str, allow: tuple[str, ...] = (), most: int = 30) -> bool:
    """Words a person reads: no identifiers, brackets, paths; `allow` are names that may appear (repositories)."""
    t = str(text or "")
    for a in allow:
        t = t.replace(a, "x")
    return bool(t.strip()) and len(t.split()) <= most and not CODE.search(t)


def _numbered(m: Map, r: dict) -> tuple[list[str], dict[str, str], bool]:
    """The record's clauses as numbered lines (top level first, then one level in), number -> at, and whether cut."""
    lines, at = [], {}
    top = [c for c in r.get("clauses") or [] if c.get("c") not in ("setup", "passthrough", "lookup")]
    inner = [x for c in top for x in c.get("clauses") or [] if x.get("c") not in ("setup", "passthrough", "lookup")]
    rows = [{"c": "when", "expr": " AND ".join(x.get("when") or []), "then": x.get("then"), "at": x.get("at")} for x in r.get("rows") or []]
    for c in (rows + top + inner)[:MAX_CLAUSES]:
        text = clause_text(m, {**c, "clauses": None})
        if text:
            n = str(len(lines) + 1)
            lines.append(f"{n}. {text[:170]}")
            at[n] = c.get("at") or ""
    return lines, at, len(rows + top + inner) > MAX_CLAUSES


def run(m: Map, runner, answers: verdicts.Answers | None, log=print, select: list[str] | None = None, cwd: Path | None = None) -> dict:
    """Model summaries for the groups (and single values) that hold a value worked out in code, or that `select` names."""
    recs = {r["of"]: r for r in m.records if r.get("of")}
    stats = {"groups": 0, "sentences": 0, "aspects": 0, "rejected": 0, "calls": 0, "cached": 0, "cost_usd": 0.0}
    pats = [re.compile(p, re.I) for p in select or []]

    def wanted(v: str) -> bool:
        name = (m.things.get(v) or {}).get("name") or v
        if pats:
            return any(p.search(name) or p.search(v.split("#")[-1]) for p in pats)
        return (m.things.get(v) or {}).get("found") == "read" and not (m.things.get(v) or {}).get("helper")
    grouped = [[v for v in g if v in recs] for g in groups(m)]
    in_group = {v for g in grouped for v in g}
    todo = [g for g in grouped if any(wanted(v) for v in g)] + [[v] for v in sorted(recs) if v not in in_group and wanted(v)]
    repos = tuple(sorted({_repo(v) for v in recs}, key=len, reverse=True))
    for g in todo:
        g = g[:8]
        places, ats = [], {}
        for k, v in enumerate(g):
            lines, at, cut = _numbered(m, recs[v])
            if not lines:
                continue
            pid = f"P{k + 1}"
            ats[pid] = (v, at)
            ins = [str(i.get("name") if isinstance(i, dict) else i) for i in recs[v].get("inputs") or []]
            places.append(f"PLACE {pid} (repository {_repo(v)}; inputs: {', '.join(ins[:12]) or 'not listed'}"
                          f"{'; LIST CUT: more clauses exist' if cut else ''})\n" + "\n".join(lines))
        if not places:
            continue
        text = PROMPT + "\n" + "\n\n".join(places)
        ck = answers.key(STEP, text, [], VERSION, "sonnet") if answers else ""
        got = answers.get(ck) if answers else None
        if got is not None:
            out = got.get("answer") or {}
            stats["cached"] += 1
        else:
            try:
                runner.tell(STEP, 1)
            except AttributeError:
                pass
            try:
                res = runner.run(text, SCHEMA, cwd or Path("."), model="sonnet", max_budget_usd=1.0, timeout_s=600)
            except AgentError as e:
                from .estimate import NotAsked
                if isinstance(e, NotAsked):
                    continue        # a build that asks nothing: the next group may have a stored answer
                log(f"values in words: stopped: {str(e)[:120]}")
                break
            out = res.output or {}
            stats["calls"] += 1
            stats["cost_usd"] += res.cost_usd
            if answers is not None and out:
                answers.put(ck, {"kind": STEP, "answer": out, "model": "sonnet", "at": verdicts.now()})
                answers.save()
        stats["groups"] += 1
        for v, _ in ats.values():       # an earlier answer for these places gives way to this one, kept or not
            if (recs[v].get("summary") or {}).get("found") == "read":
                recs[v].pop("summary")
        diff = str(out.get("difference") or "").strip()
        diff = diff if len(places) > 1 and is_plain(diff, repos, 40) and not THIN.search(diff) else ""
        for p in out.get("places") or []:
            if p.get("place") not in ats:
                continue
            v, at = ats[p["place"]]
            cites = [at[c] for c in dict.fromkeys(str(x) for x in p.get("cites") or []) if at.get(c)]
            if not is_plain(p.get("sentence"), repos) or not cites or THIN.search(str(p.get("sentence"))):
                stats["rejected"] += 1
                continue
            recs[v]["summary"] = {"says": str(p["sentence"]).strip(), "cites": cites[:6], "aspects": [], "differs": diff,
                                  "found": "read", "model": "sonnet", "check": ["cited", "plain"]}
            stats["sentences"] += 1
        for a in out.get("aspects") or []:
            if not is_plain(a.get("name"), repos, 6):
                stats["rejected"] += 1
                continue
            for c in a.get("cells") or []:
                if c.get("place") not in ats:
                    continue
                v, at = ats[c["place"]]
                s = recs[v].get("summary")
                if not s or s.get("found") != "read":
                    continue
                cites = [at[x] for x in dict.fromkeys(str(x) for x in c.get("cites") or []) if at.get(x)]
                has = str(c.get("has") or "unknown").lower()
                if has not in ("yes", "no", "differs") or (has in ("yes", "differs") and not cites):
                    has, cites = "unknown", []
                note = str(c.get("note") or "").strip()
                s["aspects"].append({"name": str(a["name"]).strip(), "has": has, "note": note if is_plain(note, repos, 10) else "",
                                     "cites": cites[:4]})
                stats["aspects"] += 1
    log(f"values in words: {stats['groups']} groups, {stats['sentences']} sentences, {stats['aspects']} aspect cells, "
        f"{stats['rejected']} rejected; {stats['calls']} calls, {stats['cached']} answers reused, ${stats['cost_usd']:.2f} (estimate)")
    return stats


# ---- what is on a page: one line per chart, table, tile, list or form (components.py found them) -------------------------------

PAGE_STEP = "arch_page_line"
PAGE_VERSION = "5"
FRAGMENT_WORDS = 14        # a short line may run a little over the twelve words asked for
LEAD_IN = re.compile(r"^(?:shows?|lists?|displays?|a |an |the |this |form that)\b", re.I)
PAGE_MODEL = "opus"
NOT_TRACED = {"no_call": "no data call found", "outside": "data from outside the connected code",
              "unread": "code behind its data not read", "no_line": "no line passed the checks",
              "not_asked": "not put in words yet", "which": "which of the page's data calls feeds it is not known",
              "refuted": "a line was drawn, but the block's own code disagrees with it"}
PAGE_PROMPT = """You describe what is on one page of a product, for a reader who does not read code.
Below: the page's BLOCKS (charts, tables, tiles, lists, forms), each with its title, the texts shown in it and the
ROUTES it gets data from; then each ROUTE with the stores it reads, the VALUES its code works out (each a short
record taken from the code) and, where given, lines of CODE on the route's own paths (pieces of the statements it
builds, and arithmetic). Use ONLY what is given.

For each block answer:
- `short`: a fragment of at most 12 words, not a sentence, in the shape `what = how · scope`, for example
  "Suggested repayments = paid − share per person · largest debtor paired with largest creditor" or
  "Cost by source = sum of priced cost · per source · selected period". No "Shows", "Lists", "A form that".
- `line`: ONE plain sentence (at most 30 words) saying the same in full: what the block shows and how it is calculated:
  which records, which filter or time window, which arithmetic.
  Both in plain words only: no function, file, table or column names as written in code (say "gateway request logs",
  not a name with underscores), no brackets, no code.
- `cites`: the ids the sentence rests on (a route "R2", a value "R2.V3", a code line "R2.F1.L4", a label "B1.L2"); at
  least one route, value or code line.
- If the routes and values given do not say how the block's numbers are calculated, do not guess: give `line` = ""
  and `why` = a few plain words (for example "the route's values do not show which one feeds this table").
Each block lists only the routes its own lines read, and where known the fields it reads off the response: describe
the value that fills those fields, not another block's. A route works out many values: when you cannot tell which of
them this block shows, do not pick a likely one; give `line` = "" and say so in `why`.
A block marked "data handed down" takes its page's one data call.
"""
CLIENT_SHOWN = 6        # expressions of a block's own arithmetic shown to the line step
CLIENT_RULE = """A block that lists "arithmetic in its own code" works its figure out in the browser from the fields it reads: its line
says that arithmetic in plain words and cites it (for example "B2.A1"); the route's values are what goes into it. Do not
describe a server value as the block's figure when its own arithmetic says otherwise.
"""
FIELD_RULE = """A block that lists "values behind its fields" reads those values of its route and no other: its line rests on them
(the first ones are the field's own calculation, the later ones what it was made from). When they do not say how the
block's figure is worked out, give `line` = "" and say so in `why`; do not use another value of the route.
"""
PAGE_SCHEMA = {"type": "object", "properties": {"blocks": {"type": "array", "items": {"type": "object", "properties": {
    "block": {"type": "string"}, "short": {"type": "string"}, "line": {"type": "string"}, "why": {"type": "string"},
    "cites": {"type": "array", "items": {"type": "string"}}}, "required": ["block", "line"]}}}, "required": ["blocks"]}


def register() -> None:
    """Both paid steps of this module in the run budget; called by the commands that pay, before the run is opened (not on import)."""
    budget.register_queue_kind("arch_summary", step=STEP, label="values in plain words", next_step="arch_build_agent",
                               items_per_call=1, cost=(0.03, 0.10), small=True)
    budget.register_queue_kind("arch_page_line", step=PAGE_STEP, label="what is on each page, in plain words",
                               next_step="arch_build_agent", items_per_call=1, cost=(0.10, 0.30), small=True)
    budget.register_queue_kind("arch_block_trace", step="arch_block_trace", label="which call feeds a block",
                               next_step="arch_build_agent", items_per_call=1, cost=(0.05, 0.20), small=True)
    budget.register_queue_kind("arch_line_check", step="arch_line_check", label="each line checked against the block's own code",
                               next_step="arch_build_agent", items_per_call=1, cost=(0.05, 0.20), small=True)


def _fan(m: Map) -> dict[str, int]:
    """value -> how many entry points hold it."""
    fan: dict[str, int] = defaultdict(int)
    for e in m.of_type("entry"):
        for v in e.get("logic") or []:
            fan[v] += 1
    return fan


def _tokens(text: str) -> set[str]:
    """The words of a name, a label or a field (`opportunityTokens`, `opportunity_tokens`, "Opportunity tokens"), for matching."""
    return {w.lower().rstrip("s") for w in re.findall(r"[A-Za-z][a-z]+|[A-Z]{2,}(?![a-z])", text) if len(w) > 3}


def _route_lines(m: Map, recs: dict, eid: str, most: int = 14, fan: dict | None = None, hint: set | None = None,
                 first: list | None = None, order: list | None = None) -> tuple[list[str], dict[str, str], bool]:
    """One route for the prompt: stores read and written, and its values: those named like what the blocks that read
    the route show (`hint`: words of their titles, labels and response fields) first, then the route's own (held by few
    entry points), those already in words before the rest."""
    from .export import record_text
    e = m.things.get(eid) or {}
    stores = [(m.things.get(s) or {}).get("name") or s.split("/")[-1] for s in e.get("reads") or []]
    writes = [(m.things.get(x.get("writes")) or {}).get("name") for x in e.get("effects") or [] if x.get("writes")]
    vals = [v for v in e.get("logic") or [] if v in recs and "@" not in v]
    fan = fan or {}
    near = {v: min(len(_tokens((m.things.get(v) or {}).get("name") or "") & hint), 3) for v in vals} if hint else {}
    vals.sort(key=lambda v: (-near.get(v, 0), min(fan.get(v, 1), 50) // 5, not (recs[v].get("summary") or {}).get("says"), v))
    if first:       # the values behind the fields the page's blocks read (fieldmap.py) come before the rest, in the order given
        rank = {v: k for k, v in reversed(list(enumerate(first)))}
        vals.sort(key=lambda v: rank.get(v, len(rank)))
    if order is not None:
        order.extend(vals[:most])
    lines, at = [], {}
    for k, v in enumerate(vals[:most], 1):
        text = (recs[v].get("summary") or {}).get("says") or record_text(m, recs[v], 40)[:150]
        name = (m.things.get(v) or {}).get("name") or ""
        lines.append(f"  V{k} ({words(name)}): {text}")
        at[f"V{k}"] = (m.things.get(v) or {}).get("at") or ""
    head = [f"  reads: {', '.join(dict.fromkeys(stores[:10])) or 'nothing seen'}"
            + (f"; writes: {', '.join(dict.fromkeys(w for w in writes[:6] if w))}" if any(writes) else "")]
    return head + lines + ([f"  ({len(vals) - most} more values not shown)"] if len(vals) > most else []), at, bool(stores or writes or vals)


CALC_EXPR = re.compile(r"\b(?:SUM|COUNT|AVG|MIN|MAX|UNIQ\w*|QUANTILE\w*|COUNTIF|SUMIF|ROUND|MEDIAN)\s*\(|[\w)\]]\s*[*/+\-]\s*[\w(]", re.I)


def is_calculation(r: dict) -> bool:
    """A value that is worked out, not a stored field passed on: an aggregate, arithmetic, a grouping, a time window, a
    decision, a formula, or steps read from code."""
    if r.get("formula") or r.get("rows"):
        return True
    for c in _walk(r.get("clauses")):
        k = c.get("c")
        if k in ("per", "having", "step", "when") or c.get("time"):
            return True
        if k == "measure" and (str(c.get("agg") or "") not in ("", "expr") or CALC_EXPR.search(str(c.get("expr") or ""))):
            return True
    return False


def calculated(m: Map, recs: dict, b: dict, fan: dict) -> bool:
    """Is the block a calculated one (shown, asked) or a plain one (rows shown or saved as stored: counted, folded)?
    With a data source: its routes' own values hold a calculation, or one of them differs from the same value elsewhere.
    Without one: a chart, tile or table is taken as calculated (its number is not traced yet), a list is plain. A form
    and the frame around a section's pages are plain."""
    if b.get("client"):         # its own code works a number out from the data it reads (clientcalc.py); a ranking or a filter alone does not count
        from .clientcalc import calculated as makes_a_number
        if makes_a_number(b):
            return True
    if b.get("kind") == "form" or b.get("frame"):
        return False
    routes = [r for r in b.get("routes") or [] if r in m.things]
    if not routes:
        return b.get("kind") in ("chart", "tile", "table")
    for r in routes:
        vals = [v for v in m.things[r].get("logic") or [] if v in recs and "@" not in v]
        vals.sort(key=lambda v: (min(fan.get(v, 1), 50) // 5, v))
        if any(is_calculation(recs[v]) or (recs[v].get("summary") or {}).get("differs") for v in vals[:14]):
            return True
    return b.get("kind") in ("chart", "tile")


def plain_label(b: dict) -> str:
    """What a plain block is, said without a model: its kind and whether a data call of its own is known."""
    n = len(b.get("routes") or [])
    if b.get("frame"):
        return "frame around the section's pages"
    if b.get("kind") == "form":
        return f"form · entered values, {n} data call{'s' if n != 1 else ''}" if n else "form · its data call is not known"
    return f"{b.get('kind')} · rows as stored, {n} data call{'s' if n != 1 else ''}" if n else f"{b.get('kind')} · its data call is not known"


def _waiting(b: dict) -> bool:
    return b.get("calc", True) and (b.get("why") in ("not_asked", "no_line") or str(b.get("why") or "").startswith("says: "))


def blocks_apply(m: Map) -> dict:
    """What can be said of each block without a model: why it is not traced (no call, a call that ends outside, code not
    read), or that it waits for the model step. A line is never taken from a route's value by parsing alone: a route
    with one value in words gave that value's sentence to blocks it does not feed."""
    recs = {r["of"]: r for r in m.records if r.get("of")}
    stats: dict[str, int] = defaultdict(int)
    fan = _fan(m)
    for p in (m.product.get("components") or {}).get("pages") or []:
        for b in p["blocks"]:
            b["calc"] = calculated(m, recs, b, fan)
            b.pop("plain", None)
            if not b["calc"]:       # a plain block: a label from the code, no line and no question
                b["plain"] = plain_label(b)
                b.pop("summary", None)
                b.pop("why", None)
                stats["plain"] += 1
                continue
            if (b.get("summary") or {}).get("found") == "read" and not THIN.search(b["summary"].get("says") or ""):
                stats["line"] += 1
                continue
            if (b.get("summary") or {}).get("found") == "read":        # a stored line that admits the records do not say: not a line
                b["why"] = "no_line"
            b.pop("summary", None)
            routes = [r for r in b.get("routes") or [] if r in m.things]
            if not routes and b.get("client"):
                if b.get("why") != "refuted" and not _waiting(b):
                    b["why"] = "not_asked"      # no data call of its own is known, but its own arithmetic can be put in words
            elif not routes:
                b["why"] = "outside" if b.get("outside") else "which" if b.get("which") else "no_call"
            elif not any(_route_lines(m, recs, r)[2] for r in routes):
                b["why"] = "unread"
            elif b.get("why") == "refuted":
                pass        # its line failed the check against the block's own code: it stays so until the block or its records change
            elif not _waiting(b):       # which of a route's values feeds this block is not a parsed fact: the model step says, or nobody
                b["why"] = "not_asked"
            stats[b["why"] if b.get("why") in NOT_TRACED else "no_line"] += 1
    return dict(stats)


SQL_PIECE = re.compile(r"\b(?:SELECT|FROM|WHERE|GROUP BY|ORDER BY|HAVING|JOIN|UNION|LIMIT)\b|\b(?:sum|count|avg|min|max|uniq\w*|quantile\w*|countIf|sumIf|avgIf|coalesce|round)\s*\(", re.I)
ARITH = re.compile(r"[\w)\]]\s*[*/%]\s*[\w(]|[+\-*/]=|\.(?:sum|len|count|min|max|round|ceil|floor|abs|saturating_\w+|checked_\w+)\(|\b(?:sum|round|ceil|floor|min|max|abs|len)\(|[\w)\]]\s[+\-]\s[\w(]")
NOT_ARITH = re.compile(r"^\s*(?://|#|\*|/\*|use |import |from |pub mod|mod |package |\}|\{|\)|return;|else)|^\s*$|https?://")


def _unit_fan(m: Map) -> dict[str, int]:
    """function -> how many entry points have it on a path to something they read or write."""
    seen: dict[str, set] = defaultdict(set)
    for l in m.links:
        th = l.get("through")
        if isinstance(th, list) and l["from"].startswith("entry:"):
            for u in th:
                seen[u].add(l["from"])
    return {u: len(es) for u, es in seen.items()}


def _code_lines(m: Map, roots: dict[str, Path], eid: str, ufan: dict[str, int], functions: int, lines: int,
                texts: dict[str, list[str]], most_fan: int = 0) -> tuple[list[str], dict[str, str]]:
    """The code on one route's own paths, for the prompt: from the functions between the route and what it reads or
    writes (those few routes share first), the lines that hold a piece of a statement or arithmetic, each with its place.
    Bounded by the `page_functions` and `page_lines` settings."""
    units: dict[str, int] = defaultdict(int)
    for l in m.links:
        if l["from"] == eid and isinstance(l.get("through"), list):
            for u in l["through"]:
                units[u] += 1
    multi = len(m.product.get("repos") or []) > 1
    out, at = [], {}
    if most_fan:        # functions on the paths of many routes (sign-in, the audit writer) say nothing about this one
        units = {u: n for u, n in units.items() if ufan.get(u, 1) <= most_fan}
    picked = sorted(units, key=lambda u: (min(ufan.get(u, 1), 60) // 4, -units[u], u))[:functions]
    for k, u in enumerate(picked, 1):
        t = m.things.get(u) or {}
        mm = re.fullmatch(r"(?:([^:]+):)?(.+?):(\d+)(?:-(\d+))?", t.get("at") or "")
        if not mm:
            continue
        repo = mm.group(1) if multi and mm.group(1) in roots else next(iter(roots)) if len(roots) == 1 and not multi else mm.group(1)
        rel = mm.group(2) if multi or mm.group(1) is None else f"{mm.group(1)}:{mm.group(2)}"
        if repo not in roots:
            continue
        key = f"{repo}:{rel}"
        if key not in texts:
            try:
                texts[key] = (Path(roots[repo]) / rel).read_text(errors="replace").splitlines()
            except OSError:
                texts[key] = []
        a, b = int(mm.group(3)), int(mm.group(4) or mm.group(3))
        body = texts[key][a - 1:b]
        sql = [i for i, x in enumerate(body) if SQL_PIECE.search(x) and not NOT_ARITH.search(x)]
        ar = [i for i, x in enumerate(body) if i not in sql and ARITH.search(x) and not NOT_ARITH.search(x) and len(x.strip()) > 8]
        keep = sorted((sql[:lines] + ar[:max(lines - len(sql[:lines]), lines // 3)])[:lines + lines // 3])
        if not keep:
            continue
        out.append(f"  F{k} function {t.get('name') or '?'}")
        for j, i in enumerate(keep, 1):
            out.append(f"    F{k}.L{j}: {body[i].strip()[:170]}")
            at[f"F{k}.L{j}"] = f"{t['at'].rsplit(':', 1)[0]}:{a + i}"
    return out, at


def _block_priority(b: dict) -> tuple:
    """Spend limited calls on visible figures with evidence first. Word overlap alone is unreliable on shared routes."""
    from .clientcalc import calculated as makes_number
    arithmetic = makes_number(b)
    mapped = any((b.get("values") or {}).values()) or any((b.get("inputs") or {}).values())
    evidence = 3 if arithmetic or mapped else 2 if b.get("field_at") else 1 if b.get("fields") else 0
    return (evidence, b.get("name_from") != "file", b.get("kind") in ("tile", "chart"),
            not b.get("handed"), -len(b.get("routes") or []))


def blocks_run(m: Map, runner, answers: verdicts.Answers | None, log=print, only: str = "", cwd: Path | None = None,
               estimate: bool = False, roots: dict[str, Path] | None = None, settings: dict | None = None) -> dict:
    """One line per block. A block's answer is stored by the block itself and the records shown for its routes (and the
    prompt version): unchanged, it is used again and nothing is asked; a page is asked only for its blocks with no
    stored answer, in one call. With `roots`, each route's records come with the code on its own paths (_code_lines)."""
    import hashlib
    recs = {r["of"]: r for r in m.records if r.get("of")}
    blocks_apply(m)
    st = settings or {}
    n_fun, n_lines, n_vals = int(st.get("page_functions", 8)), int(st.get("page_lines", 14)), int(st.get("page_values", 18))
    # (page, route) -> words of that page's calculated blocks that read the route: what a page is shown depends on its own
    # blocks only, so a block added or dropped on another page does not make this page's stored lines wait again
    hints: dict[tuple, set[str]] = defaultdict(set)
    for p in (m.product.get("components") or {}).get("pages") or []:
        for b in p["blocks"]:
            if b.get("calc") and b.get("routes"):
                ws = _tokens(" ".join([b["name"]] + [x[0] for x in b["labels"][:6]] + [f.split(".", 1)[-1] for f in b.get("fields") or []]))
                for r in b["routes"]:
                    hints[(p["page"], r)] |= ws
    repos = tuple(sorted({_repo(v) for v in recs}, key=len, reverse=True))
    fan, ufan = _fan(m), _unit_fan(m) if roots else {}
    texts: dict[str, list[str]] = {}
    route_cache: dict[tuple, tuple[list[str], dict[str, str]]] = {}
    here = [""]         # the page being read: a route's text is per page
    # With the `page_field_values` setting: the values behind the response fields a block reads (fieldmap.py: a field's own
    # calculation, then what it was made from) are shown first, named on the block, and the block's line may cite no other
    # value of that route. Off by default: it changes what the step is shown, so every stored line waits to be asked again.
    by_field = bool(st.get("page_field_values"))
    lead: dict[tuple, list[str]] = defaultdict(list)
    shown: dict[tuple, list[str]] = {}
    if by_field:
        for tier in ("values", "inputs"):
            for p in (m.product.get("components") or {}).get("pages") or []:
                for b in p["blocks"]:
                    if b.get("calc"):
                        for r, vs in (b.get(tier) or {}).items():
                            lead[(p["page"], r)] += [v for v in vs if v not in lead[(p["page"], r)]]

    def behind(b: dict, r: str) -> list[str]:
        """The values behind the block's fields on one route, as the ids the prompt shows them under ("V3")."""
        route_text(r)
        own = list(dict.fromkeys(((b.get("values") or {}).get(r) or []) + ((b.get("inputs") or {}).get(r) or [])))
        return [f"V{shown[(here[0], r)].index(v) + 1}" for v in own if v in shown.get((here[0], r), ())] if by_field else []

    def route_text(r: str) -> tuple[list[str], dict[str, str]]:
        k = (here[0], r)
        if k not in route_cache:
            shown[k] = []
            lines, at, _ = _route_lines(m, recs, r, n_vals + min(len(lead.get(k) or ()), 12), fan=fan, hint=hints.get(k), first=lead.get(k), order=shown[k])
            code, cat = _code_lines(m, roots, r, ufan, n_fun, n_lines, texts) if roots else ([], {})
            route_cache[k] = (lines + (["  code on this route's own paths:"] + code if code else []), {**at, **cat})
        return route_cache[k]

    def block_key(b: dict, kind: str = "", source: str = "") -> str:
        body = json.dumps({"n": b["name"], "k": kind or b["kind"], "l": [x[0] for x in b["labels"][:10]], "h": bool(b.get("handed")), "f": b.get("fields") or [],
                           **({"ca": [x.get("expr") for x in b["client"][:CLIENT_SHOWN]]} if b.get("client") else {}),
                           **({"fv": [behind(b, r) for r in b["routes"][:8] if r in m.things]} if by_field else {}),
                           "r": [[m.things[r].get("name", "")] + route_text(r)[0] for r in b["routes"][:8] if r in m.things]}, sort_keys=True)
        digest = hashlib.sha256((body + source).encode()).hexdigest()
        return answers.key(PAGE_STEP, digest, [], PAGE_VERSION, PAGE_MODEL) if answers else digest

    def source_key(p: dict, b: dict) -> str:
        # Two components can show the same text and arithmetic in different files. Their citations aren't interchangeable.
        return json.dumps([p.get("repo"), b["at"], b.get("lines"), b["labels"][:10],
                           [[x.get("at"), x.get("kind")] for x in (b.get("client") or [])[:CLIENT_SHOWN]],
                           [[r, m.things[r].get("at"), route_text(r)[1]] for r in b["routes"][:8] if r in m.things]],
                          sort_keys=True)

    def settle(b: dict, line: str, why: str, cites: list[str], rooted: bool, short: str = "") -> str:
        if line and is_plain(line, repos, 36) and rooted and not THIN.search(line):
            b["summary"] = {"says": line, "cites": cites[:6], "found": "read", "model": PAGE_MODEL, "check": ["cited", "plain"]}
            frag = re.sub(r"\s+", " ", short).strip().rstrip(".")
            bare = re.sub(r"\s[=·−×÷+]\s|[=·−×÷+]", " ", frag)
            if frag and is_plain(bare, repos, FRAGMENT_WORDS) and not LEAD_IN.search(frag) and not THIN.search(frag):
                b["summary"]["short"] = frag
            b.pop("why", None)
            return "lines"
        b["why"] = "says: " + why[:90] if not line and why and is_plain(why, repos, 20) else "no_line"
        return "rejected" if line else "no_line"
    stats = {"pages": 0, "blocks_asked": 0, "reused": 0, "lines": 0, "no_line": 0, "rejected": 0, "calls": 0, "cost_usd": 0.0}
    per_page = 14
    candidates = []
    keys = {}
    for p in (m.product.get("components") or {}).get("pages") or []:
        if only and not re.search(only, p["page"]):
            continue
        fresh = []
        here[0] = p["page"]
        for b in p["blocks"]:
            if not _waiting(b):
                continue
            # a line stored when the block was read as another kind still describes it: the kind is a label, not the data
            source = source_key(p, b) if b.get("at") else ""
            keys[id(b)] = block_key(b, source=source) if source or answers else id(b)
            got = None
            if answers:
                kinds = (b["kind"],) + tuple(k for k in BLOCK_KINDS if k != b["kind"])
                # Also try earlier keys without the citation locations, so existing maps can refresh offline.
                got = answers.get(keys[id(b)])
                if got is None:
                    other = (block_key(b, k, source) for k in kinds[1:])
                    got = next((hit for key in other if (hit := answers.get(key)) is not None), None)
                if got is None and source:
                    got = next((hit for k in kinds if (hit := answers.get(block_key(b, k))) is not None), None)
            if got is not None and (not estimate or runner is None):
                a = got.get("answer") or {}
                stats[settle(b, str(a.get("line") or ""), str(a.get("why") or ""), list(a.get("cites") or []), bool(a.get("rooted")),
                             str(a.get("short") or ""))] += 1
                stats["reused"] += 1
            elif got is None:
                fresh.append(b)
            else:
                stats["reused"] += 1
        if fresh:
            fresh.sort(key=_block_priority, reverse=True)
            candidates.append((p, fresh))
    # Schedule the strongest pages first, preserving the displayed order of pages and blocks in the map.
    candidates.sort(key=lambda pair: [_block_priority(b) for b in pair[1][:per_page]], reverse=True)
    todo = []
    selected = set()
    copies = defaultdict(list)
    waiting = []
    for p, fresh in candidates:
        ask, routes = [], set()
        for b in fresh:
            key = keys[id(b)]
            needed = {r for r in (b.get("routes") or [])[:8] if r in m.things}
            # Never pay for a block after earlier blocks used up the slots for its data calls.
            if key in selected or len(ask) == per_page or len(routes | needed) > 8:
                waiting.append(b)
                continue
            selected.add(key)
            ask.append(b)
            routes.update(needed)
        if ask:
            todo.append((p, ask))
    for b in waiting:
        if keys[id(b)] in selected:
            copies[keys[id(b)]].append(b)
    stats["duplicates"] = sum(map(len, copies.values()))
    deferred = len(waiting) - stats["duplicates"]
    stats["planned"] = len(selected)
    stats["pages"] = len(todo)
    stats["deferred"] = deferred
    if deferred and (runner is not None or estimate):
        log(f"{deferred} more page blocks deferred (up to {per_page} blocks and 8 data calls per page per run).")
    low, high = budget.STEP_COST.get(PAGE_STEP, (0.10, 0.30))
    if runner is not None or estimate:
        log(f"what is on each page: {len(todo)} pages to ask on {PAGE_MODEL} ({stats['planned']} distinct blocks; "
            f"{stats['duplicates']} repeats; {stats['reused']} blocks have a stored answer), estimate ${low * len(todo):.2f} to ${high * len(todo):.2f}")
    if estimate or runner is None:      # no runner: the stored answers were applied, nothing is asked
        return stats
    for p, ask in todo:
        here[0] = p["page"]
        rids: dict[str, str] = {}
        for b in ask:
            for r in (b.get("routes") or [])[:8]:
                if r in m.things and len(rids) < 8:
                    rids.setdefault(r, f"R{len(rids) + 1}")
        ats: dict[str, str] = {}
        text = [PAGE_PROMPT + (FIELD_RULE if by_field else "") + (CLIENT_RULE if any(b.get("client") for b in ask) else ""), f"PAGE {p['name']} ({(m.things.get(p['page']) or {}).get('name', '')})", "", "BLOCKS"]
        mine: dict[int, set[str]] = {}
        for k, b in enumerate(ask, 1):
            labs = "; ".join(f"L{j} \"{x[0]}\"" for j, x in enumerate(b["labels"][:10], 1))
            for j, x in enumerate(b["labels"][:10], 1):
                place = b["at"].rsplit(":", 1)[0]       # a label taken from the component the block renders is cited in that file
                ats[f"B{k}.L{j}"] = f"{place[:len(place) - len(b['file'])] + x[2] if len(x) > 2 else place}:{x[1]}"
            text.append(f"B{k} [{b['kind']}] \"{b['name']}\"{' (data handed down)' if b.get('handed') else ''}; routes: "
                        f"{', '.join(rids[r] for r in b['routes'] if r in rids) or 'none'}; texts: {labs or 'none'}"
                        + (f"; fields it reads: {', '.join(b['fields'])}" if b.get("fields") else ""))
            for j, x in enumerate((b.get("client") or [])[:CLIENT_SHOWN], 1):       # the arithmetic in the block's own code, citable
                ats[f"B{k}.A{j}"] = str(x.get("at") or "")
                text[-1] += f"{'; arithmetic in its own code:' if j == 1 else ';'} A{j} [{x.get('kind') or 'arithmetic'}] `{str(x.get('expr') or '')[:160]}`"
            mine[k] = {f"{rids[r]}.{v}" for r in b["routes"] if r in rids for v in behind(b, r)}
            if mine[k]:
                text[-1] += f"; values behind its fields: {', '.join(sorted(mine[k], key=lambda x: [int(n) for n in re.findall(r'[0-9]+', x)]))}"
        text.append("\nROUTES")
        for r, rid in rids.items():
            lines, at = route_text(r)
            ats[rid] = (m.things[r].get("at") or "")
            for kk, a in at.items():
                ats[f"{rid}.{kk}"] = a
            text += [f"{rid} {m.things[r].get('name', '')}"] + lines
        try:
            runner.tell(PAGE_STEP, 1)
        except AttributeError:
            pass
        try:
            res = runner.run("\n".join(text), PAGE_SCHEMA, cwd or Path("."), model=PAGE_MODEL, max_budget_usd=1.0, timeout_s=600)
        except AgentError as e:
            log(f"what is on each page: stopped at {p['name']}: {str(e)[:120]}")
            break
        out = res.output or {}
        stats["calls"] += 1
        stats["cost_usd"] += res.cost_usd
        by = {str(a.get("block")): a for a in out.get("blocks") or []}
        for k, b in enumerate(ask, 1):
            a = by.get(f"B{k}")
            if a is None:
                continue        # no answer for this block: it stays waiting, nothing is stored
            line, why, short = str(a.get("line") or "").strip(), str(a.get("why") or "").strip(), str(a.get("short") or "").strip()
            cites = [ats[c] for c in dict.fromkeys(str(x) for x in a.get("cites") or []) if ats.get(c)]
            own = {rids[r] for r in b["routes"] if r in rids}       # the line must rest on the block's own source, and on no other block's
            cited = {str(c).split(".")[0] for c in a.get("cites") or [] if str(c).startswith("R") and ats.get(str(c))}
            rooted = bool(cited) and cited <= own
            if b.get("client") and not cited:       # a line about the block's own arithmetic rests on that arithmetic
                rooted = any(re.fullmatch(rf"B{k}\.A\d+", str(c)) and ats.get(str(c)) for c in a.get("cites") or [])
            if mine.get(k):     # a block told which values are behind its fields may cite no other value of its routes
                rooted = rooted and all(str(c) in mine[k] for c in a.get("cites") or [] if re.fullmatch(r"R\d+\.V\d+", str(c)))
            if answers is not None:
                answers.put(keys[id(b)], {"kind": PAGE_STEP, "answer": {"line": line, "short": short, "why": why, "cites": cites, "rooted": rooted},
                                           "model": PAGE_MODEL, "at": verdicts.now()})
            for instance in [b, *copies.get(keys[id(b)], ())]:
                stats[settle(instance, line, why, cites, rooted, short)] += 1
            stats["blocks_asked"] += 1
        if answers is not None:
            answers.save()
    log(f"what is on each page: {stats['lines']} lines, {stats['no_line']} without, {stats['rejected']} rejected; "
        f"{stats['calls']} calls for {stats['blocks_asked']} blocks, {stats['reused']} stored answers used, ${stats['cost_usd']:.2f} (estimate)")
    return stats


# ---- a calculated block the reader could not give a data call: one narrow question, the answer checked hop by hop --------------

TRACE_STEP = "arch_block_trace"
TRACE_VERSION = "1"
TRACE_PROMPT = """You trace where blocks of one web page get their data. Use ONLY the source lines given below.
CALLS lists the page's data calls, each with the lines around the place it is made. Each BLOCK gives the lines of the
block itself, the declarations of its file, and where its component is rendered in the file above it.
For each block say which ONE call feeds it, or "unknown" when the lines do not show it (do not guess from names alone).
`hops`: the lines that carry the data from the call to the block, in order from the block back to the call: each a
file, a line number and the name on that line that carries the data (a variable, a prop, a field). At least one hop
inside the block's own lines and one at the place the call is made. `field`: the response field the block reads, or "".
"""
TRACE_SCHEMA = {"type": "object", "properties": {"blocks": {"type": "array", "items": {"type": "object", "properties": {
    "block": {"type": "string"}, "call": {"type": "string"}, "field": {"type": "string"},
    "hops": {"type": "array", "items": {"type": "object", "properties": {
        "file": {"type": "string"}, "line": {"type": "integer"}, "name": {"type": "string"}}, "required": ["file", "line", "name"]}}},
    "required": ["block", "call"]}}}, "required": ["blocks"]}


def blocks_trace(m: Map, runner, answers: verdicts.Answers | None, log=print, roots: dict[str, Path] | None = None, only: str = "",
                 cwd: Path | None = None, estimate: bool = False) -> dict:
    """For calculated blocks with no data call of their own on a page that has calls: ask which call feeds the block,
    one call per page, and keep an answer only when every hop it cites exists, holds the name it claims, each hop is in
    the same file as the one before or in a file that imports it (or is imported by it), and the hops include a line of
    the block and the line the call is made on. A kept answer gives the block that one route; the
    line step then runs as for any block. Stored per block and its lines, so it is paid once."""
    import hashlib
    stats = {"pages": 0, "blocks": 0, "traced": 0, "unknown": 0, "rejected": 0, "reused": 0, "calls": 0, "cost_usd": 0.0}
    if not roots:
        return stats
    blocks_apply(m)
    multi = len(m.product.get("repos") or []) > 1
    cache: dict[tuple, list[str]] = {}

    def lines_of(repo: str, f: str) -> list[str]:
        if (repo, f) not in cache:
            try:
                cache[(repo, f)] = (Path(roots[repo]) / f).read_text(errors="replace").splitlines()
            except (OSError, KeyError):
                cache[(repo, f)] = []
        return cache[(repo, f)]

    def numbered(repo: str, f: str, a: int, b: int) -> list[str]:
        src = lines_of(repo, f)
        return [f"  {f}:{i}: {src[i - 1][:180]}" for i in range(max(a, 1), min(b, len(src)) + 1)]
    todo = []
    for p in (m.product.get("components") or {}).get("pages") or []:
        if only and not re.search(only, p["page"]) or not p.get("calls") or p.get("repo") not in roots:
            continue
        want = [b for b in p["blocks"] if b.get("calc") and not b.get("routes") and b.get("why") in ("which", "no_call") and b.get("lines")]
        if not want:
            continue
        repo = p["repo"]
        calls_text = ["CALLS"]
        for k, (c, f, ln) in enumerate(p["calls"], 1):
            calls_text += [f"C{k} {(m.things.get(c) or {}).get('name') or c}, made at {f}:{ln}"] + numbered(repo, f, ln - 2, ln + 2)
        parts = {}
        for b in want[:6]:
            la, lb = b["lines"]
            src = lines_of(repo, b["file"])
            decl = [i + 1 for i, x in enumerate(src) if re.match(r"\s*(?:export\s+)?(?:default\s+)?(?:const|let|var|function)\b", x) and not la <= i + 1 <= lb][:50]
            names = re.findall(r"export\s+(?:default\s+)?(?:function|const)\s+(\w+)", "\n".join(src))
            above = []
            if b.get("above") and names:
                up = lines_of(repo, b["above"])
                hits = [i + 1 for i, x in enumerate(up) if any(re.search(rf"<{re.escape(n)}\b", x) for n in names)][:3]
                above = [x for h in hits for x in numbered(repo, b["above"], h - 4, h + 6)]
            text = [f"\"{b['name']}\" [{b['kind']}] in {b['file']}, lines {la}-{lb}"] + numbered(repo, b["file"], la, min(lb, la + 90)) + \
                ["  declarations of its file:"] + [x for i in decl for x in numbered(repo, b["file"], i, i)] + \
                (["  where it is rendered:"] + above if above else [])
            parts[id(b)] = (b, "\n".join(text))
        todo.append((p, repo, calls_text, parts))
    for p, repo, calls_text, parts in todo:
        fresh = []
        for b, text in parts.values():
            ck = answers.key(TRACE_STEP, hashlib.sha256(("\n".join(calls_text) + text).encode()).hexdigest(), [], TRACE_VERSION, PAGE_MODEL) if answers else ""
            got = answers.get(ck) if answers else None
            if got is not None:
                stats["reused"] += 1
                _take_trace(m, p, repo, b, got.get("answer") or {}, lines_of, multi, stats)
            else:
                fresh.append((b, text, ck))
        if not fresh:
            continue
        stats["pages"] += 1
        stats["blocks"] += len(fresh)
        if estimate or runner is None:
            continue
        prompt = "\n".join([TRACE_PROMPT] + calls_text + [""] + [f"BLOCK B{k} {text}" for k, (_, text, _) in enumerate(fresh, 1)])
        try:
            runner.tell(TRACE_STEP, 1)
        except AttributeError:
            pass
        try:
            res = runner.run(prompt, TRACE_SCHEMA, cwd or Path("."), model=PAGE_MODEL, max_budget_usd=1.0, timeout_s=600)
        except AgentError as e:
            log(f"which call feeds a block: stopped: {str(e)[:120]}")
            break
        stats["calls"] += 1
        stats["cost_usd"] += res.cost_usd
        by = {str(a.get("block")): a for a in (res.output or {}).get("blocks") or []}
        for k, (b, _, ck) in enumerate(fresh, 1):
            a = by.get(f"B{k}")
            if a is None:
                continue
            if answers is not None:
                answers.put(ck, {"kind": TRACE_STEP, "answer": a, "model": PAGE_MODEL, "at": verdicts.now()})
            _take_trace(m, p, repo, b, a, lines_of, multi, stats)
        if answers is not None:
            answers.save()
    low, high = budget.STEP_COST.get(TRACE_STEP, (0.05, 0.20))
    if estimate:
        log(f"which call feeds a block: {stats['pages']} pages to ask on {PAGE_MODEL} ({stats['blocks']} blocks), estimate ${low * stats['pages']:.2f} to ${high * stats['pages']:.2f}")
    elif runner is not None:
        log(f"which call feeds a block: {stats['traced']} traced, {stats['unknown']} unknown, {stats['rejected']} rejected by the hop check; "
            f"{stats['calls']} calls for {stats['blocks']} blocks, {stats['reused']} stored answers used, ${stats['cost_usd']:.2f} (estimate)")
    return stats


def _take_trace(m: Map, p: dict, repo: str, b: dict, a: dict, lines_of, multi: bool, stats: dict) -> None:
    """Keep a traced call only when its hops check out against the files."""
    mm = re.fullmatch(r"C(\d+)", str(a.get("call") or "").strip())
    if not mm or not 0 < int(mm.group(1)) <= len(p["calls"]):
        stats["unknown"] += 1
        return
    c, cf, cl = p["calls"][int(mm.group(1)) - 1]
    la, lb = b["lines"]
    hops, in_block, at_call, last = [], False, False, ""
    for h in a.get("hops") or []:
        f, ln, name = str(h.get("file") or ""), int(h.get("line") or 0), str(h.get("name") or "")
        src = lines_of(repo, f)
        if not (0 < ln <= len(src)) or not name or not re.search(rf"(?<![\w$]){re.escape(name.split('.')[0])}(?![\w$])", src[ln - 1]):
            stats["rejected"] += 1
            return
        stem = lambda x: re.sub(r"\.\w+$", "", x.rsplit("/", 1)[-1])     # noqa: E731
        if last and last != f and not any(re.search(rf"""(?:from|import)\s*\(?\s*["'][^"']*\b{re.escape(stem(y))}["']""", "\n".join(lines_of(repo, x)))
                                          for x, y in ((last, f), (f, last))):
            stats["rejected"] += 1      # two hops in files that do not import one another: the chain does not connect
            return
        last = f
        in_block = in_block or (f == b["file"] and la <= ln <= lb)
        at_call = at_call or (f == cf and abs(ln - cl) <= 3)
        hops.append(f"{repo + ':' if multi else ''}{f}:{ln}")
    if len(hops) < 2 or not in_block or not at_call or not c.startswith("entry:"):
        stats["rejected"] += 1
        return
    b["routes"], b["traced"] = [c], {"hops": hops[:8], "field": str(a.get("field") or "")[:60]}
    b.pop("which", None)
    b["why"] = "not_asked"
    if b["traced"]["field"]:
        b["fields"] = [b["traced"]["field"]]
    stats["traced"] += 1


# ---- each line checked against the block's own code: the line step never saw what the block renders ----------------------------

CHECK_STEP = "arch_line_check"
CHECK_VERSION = "3"
CHECK_WAS = "2"         # the two-way check before it: its stored verdicts still count until a line is asked again (see blocks_check)
BLOCK_KINDS = ("chart", "table", "tile", "list", "form")
CHECK_PROMPT = """You check one-line descriptions of blocks of a web page against source code.
Each BLOCK gives its title, the LINE written about it (a short form and a full sentence), the block's OWN lines in the
front end (what it renders and which fields of its data it reads), and the CITED lines the description rests on, each
with the code that follows it. Use ONLY the lines given.
For each block answer `verdict`:
- "supported": the cited code does work out what the line says, and the block's own lines show that figure (the fields
  it renders fit what the cited code produces; the scope fits: one row or all rows, this period or another);
- "contradicted": a line of the block's OWN lines disagrees with the main claim (it renders another figure, another
  scope, or data the cited code does not produce). Give that line in `evidence` (its file and line number, exactly as
  printed) and say in `why` what it shows instead. Without such a line the verdict is not "contradicted";
- "cannot_tell": anything else: the lines given do not prove the claim and no line of the block disagrees with it (a
  detail not shown, a calculation that continues outside the lines given).
`why`: a few plain words.
"""
CHECK_SCHEMA = {"type": "object", "properties": {"blocks": {"type": "array", "items": {"type": "object", "properties": {
    "block": {"type": "string"}, "verdict": {"type": "string", "enum": ["supported", "contradicted", "cannot_tell"]}, "why": {"type": "string"},
    "evidence": {"type": "object", "properties": {"file": {"type": "string"}, "line": {"type": "integer"}}}},
    "required": ["block", "verdict"]}}}, "required": ["blocks"]}


def blocks_check(m: Map, runner, answers: verdicts.Answers | None, log=print, roots: dict[str, Path] | None = None, only: str = "",
                 cwd: Path | None = None, estimate: bool = False, before: int = 6, after: int = 34) -> dict:
    """A second question per page, for the blocks that got a line: given the block's own lines and the cited lines with
    the code after them, is the line supported, contradicted, or can it not be told? A line is dropped only when the
    verdict is "contradicted" AND it names a line of the block's own lines (checked: that file, inside the lines shown);
    then the block says "not traced" with the reason and that line. "supported" keeps the line; "cannot_tell" (and a
    line with no verdict yet) keeps it, marked as not checked. Stored per block, line and the lines shown, so it is paid
    once; with no runner the stored verdicts apply. A verdict of the earlier two-way check still counts: its "supported"
    and "cannot tell" as now, its "not supported" (which did not say whether the code disagreed) keeps the line dropped
    until the line is asked again."""
    import hashlib
    stats = {"pages": 0, "blocks": 0, "kept": 0, "dropped": 0, "unchecked": 0, "reused": 0, "earlier": 0, "calls": 0, "cost_usd": 0.0}
    if not roots:
        return stats
    multi = len(m.product.get("repos") or []) > 1
    cache: dict[tuple, list[str]] = {}

    def numbered(repo: str, f: str, a: int, b: int) -> list[str]:
        if (repo, f) not in cache:
            try:
                cache[(repo, f)] = (Path(roots[repo]) / f).read_text(errors="replace").splitlines()
            except (OSError, KeyError):
                cache[(repo, f)] = []
        src = cache[(repo, f)]
        return [f"  {f}:{i}: {src[i - 1][:200]}" for i in range(max(a, 1), min(b, len(src)) + 1)]

    def take(b: dict, a: dict) -> None:
        verdict, ev = str(a.get("verdict")), a.get("evidence") or {}
        la, lb = b["lines"]
        own = str(ev.get("file") or "").endswith(b["file"]) and la <= int(ev.get("line") or 0) <= min(lb, la + 80)
        b.pop("refuted", None)
        b.pop("refuted_at", None)
        if verdict == "supported":
            b["summary"]["check"] = sorted(set(b["summary"].get("check") or []) | {"own code"})
            b["summary"].pop("unchecked", None)
            stats["kept"] += 1
        elif (verdict == "contradicted" and own) or verdict == "not_supported":       # the second: the earlier check's stored verdict
            b.pop("summary", None)
            b["why"] = "refuted"
            b["refuted"] = str(a.get("why") or "")[:120]
            if own:
                b["refuted_at"] = f"{b['at'].rsplit(':', 1)[0]}:{int(ev['line'])}"
            stats["dropped"] += 1
        else:       # cannot tell, or "contradicted" with no line of the block to show for it: the line stays, marked
            b["summary"]["unchecked"] = str(a.get("why") or "")[:120] or "the code given does not settle it"
            stats["unchecked"] += 1
    todo = []
    copies = {}
    for p in (m.product.get("components") or {}).get("pages") or []:
        if only and not re.search(only, p["page"]) or p.get("repo") not in roots:
            continue
        fresh = []
        for b in p["blocks"]:
            sm = b.get("summary") or {}
            if not (b.get("calc") and sm.get("found") == "read" and b.get("lines")):
                continue
            la, lb = b["lines"]
            text = ["", f"  LINE short: {sm.get('short') or ''}", f"  LINE full: {sm['says']}",
                    "  OWN lines:"] + numbered(p["repo"], b["file"], la, min(lb, la + 80))
            if b.get("fields"):
                text.append(f"  fields it reads: {', '.join(b['fields'])}")
            text.append("  CITED lines:")
            shown: list[tuple[str, int, int]] = []     # a cited line comes with the code after it: a cite often points at the head of what works the value out
            for c in sm.get("cites") or []:
                mm = re.fullmatch(r"(?:([^:]+):)?(.+?):(\d+)(?:-(\d+))?", c)
                if not mm or (mm.group(1) or p["repo"]) not in roots or (mm.group(2) == b["file"] and la <= int(mm.group(3)) <= lb):
                    continue
                ln = int(mm.group(3))
                if any(f == mm.group(2) and x <= ln <= y - 8 for f, x, y in shown) or len(shown) >= 4:
                    continue
                shown.append((mm.group(2), ln - before, ln + after))
                text += [f"  cited {mm.group(2)}:{ln}"] + numbered(mm.group(1) if multi and mm.group(1) else p["repo"], mm.group(2), ln - before, ln + after)
            # the block's kind is in the text asked but not part of what was judged: a verdict stored under another kind still holds
            bodies = ["\n".join([f"\"{b['name']}\" [{k}]"] + text[1:]) for k in (b["kind"],) + tuple(k for k in BLOCK_KINDS if k != b["kind"])]
            keys = [answers.key(CHECK_STEP, hashlib.sha256(x.encode()).hexdigest(), [], v, PAGE_MODEL) for v in (CHECK_VERSION, CHECK_WAS) for x in bodies] if answers else []
            body, ck = bodies[0], keys[0] if keys else ""
            hit = next(((k, answers.get(k)) for k in keys if answers.get(k) is not None), None) if answers else None
            earlier = hit is not None and keys.index(hit[0]) >= len(bodies)
            if hit is not None and not (earlier and runner is not None and str((hit[1].get("answer") or {}).get("verdict")) == "not_supported"):
                stats["reused"] += 1
                stats["earlier"] += earlier
                if not estimate:
                    take(b, hit[1].get("answer") or {})
            else:       # no verdict, or the earlier check's "not supported" with a runner at hand: asked (again)
                if not estimate:
                    sm["unchecked"] = "not checked yet"
                # A repeated component with identical code, line and evidence needs only one independent check.
                key = (p["repo"], b.get("at"), body) if b.get("at") else id(b)
                if key in copies:
                    copies[key].append(b)
                else:
                    copies[key] = [b]
                    fresh.append((copies[key], body, ck))
        if fresh:
            todo.append((p, fresh))
    todo.sort(key=lambda pair: sorted((_block_priority(group[0]) for group, _, _ in pair[1]), reverse=True), reverse=True)
    stats["duplicates"] = sum(len(group) - 1 for group in copies.values())
    stats["pages"], stats["blocks"] = len(todo), sum(len(f) for _, f in todo)
    low, high = budget.STEP_COST.get(CHECK_STEP, (0.05, 0.20))
    if runner is not None or estimate:
        log(f"each line against the block's own code: {len(todo)} pages to ask on {PAGE_MODEL} ({stats['blocks']} lines; {stats['reused']} have a stored "
            f"verdict), estimate ${low * len(todo):.2f} to ${high * len(todo):.2f}")
    if not estimate:
        # Include pages the budget never reaches and lines omitted from an answer.
        stats["unchecked"] += stats["blocks"] + stats["duplicates"]
    if estimate or runner is None:
        return stats
    for p, fresh in todo:
        prompt = "\n".join([CHECK_PROMPT, f"PAGE {p['name']}", ""] + [f"BLOCK B{k} {body}\n" for k, (_, body, _) in enumerate(fresh, 1)])
        try:
            runner.tell(CHECK_STEP, 1)
        except AttributeError:
            pass
        try:
            res = runner.run(prompt, CHECK_SCHEMA, cwd or Path("."), model=PAGE_MODEL, max_budget_usd=1.0, timeout_s=600)
        except AgentError as e:
            log(f"each line against the block's own code: stopped at {p['name']}: {str(e)[:120]}")
            break
        stats["calls"] += 1
        stats["cost_usd"] += res.cost_usd
        by = {str(a.get("block")): a for a in (res.output or {}).get("blocks") or []}
        for k, (group, _, ck) in enumerate(fresh, 1):
            a = by.get(f"B{k}")
            if a is None:
                continue        # no verdict: the line stays unchecked and is asked again next time
            if answers is not None:
                answers.put(ck, {"kind": CHECK_STEP, "answer": {"verdict": str(a.get("verdict")), "why": str(a.get("why") or ""),
                                                                "evidence": a.get("evidence") or {}}, "model": PAGE_MODEL, "at": verdicts.now()})
            for b in group:
                stats["unchecked"] -= 1
                take(b, a)
        if answers is not None:
            answers.save()
    log(f"each line against the block's own code: {stats['kept']} supported, {stats['unchecked']} kept as not checked, {stats['dropped']} dropped; "
        f"{stats['calls']} calls for {stats['blocks']} lines, {stats['reused']} stored verdicts used ({stats['earlier']} of the earlier check), "
        f"${stats['cost_usd']:.2f} (estimate)")
    return stats
