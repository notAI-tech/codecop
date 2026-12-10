"""Define and conform: a person accepts one value's record as THE definition, and the map checks every other place that
works out the same value against it (parsed, no model, $0 except the rebuilds of `after`).

    define V [--name N]     the record of value V, normalised, is stored as an accepted learning (kind decision,
                            value.definition: clauses, their hash, the value id, the place); a second definition of the
                            same value or of one of its places replaces the first
    definitions             one line each: name, formula, state (accepted / changed since accepted / not in the map)
    conform [--value V]     per definition, every place that works out the same value (pairs.py `same_value` links,
                            across repositories, and any value whose formula has the definition's shape): conforms /
                            departs (only the difference) / cannot tell (computed in code, with the reason)
    after --base REF        a change: the defined values whose own record changed, places that now depart, new places
    questions, answer       N places work out a value in M ways and none is defined: which is the definition?

A place is never called wrong: the definition may be what is out of date. The definition never follows the code: when
the defined value's own record no longer matches the stored hash it is "changed since accepted" until a person accepts
it again or the code is put back; places are still compared with the stored clauses.

Normal form (the same for a page script's formula and a record's clauses): names cut to their last part, getters read as
the field (`getUnitPrice()` -> unit_price), camelCase as snake_case, number suffixes dropped; the formula with its named
inputs put in and the rounding taken off (pairs.py), the rounding apart; each filter, condition, group, source, helper,
constant and decision row one clause. Null checks and "the call succeeds" are guards, not compared.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path

from . import pairs
from .model import Map

FORM = 2       # the normal form's version, stored with a definition: 2 adds the filters of a query read through a function
NESTED = re.compile(r"^(?:where|per|having|limit): [a-z_$][\w$]*: ")
KINDS_ALWAYS =("where", "when", "row", "default", "per", "having")     # compared even when one side has none
KEYWORDS = {"SUM", "COUNT", "AVG", "MIN", "MAX", "ROUND", "AND", "OR", "NOT", "IS", "NULL", "IN", "CASE", "WHEN", "THEN",
            "ELSE", "END", "DISTINCT", "LIKE", "BETWEEN", "TRUE", "FALSE", "EXISTS", "AS"}
GUARD = re.compile(r"(?:\bIS\s+NOT\s+NULL|\bIS\s+NULL|<>\s*[\"']null[\"']|!==?\s*(?:null|undefined)|\bsucceeds)\s*$", re.I)
WORD = {"where": "WHERE", "when": "WHEN", "per": "GROUP BY", "from": "FROM", "uses": "uses", "lookup": "constant",
        "row": "rule", "default": "otherwise", "step": "step", "having": "HAVING", "order": "ORDER BY", "limit": "LIMIT"}


# ---- the normal form --------------------------------------------------------------------------------------------------

def _snake(n: str) -> str:
    if n.upper() == n or n in KEYWORDS:
        return n
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", n).lower()


def _names(text: str) -> str:
    """Names in one spelling: `o.getUnitPrice()` -> unit_price, `item.quantity` -> quantity, `4.99F` -> 4.99."""
    t = re.sub(r"(\d)[FfDdLl]\b", r"\1", str(text or ""))
    t = re.sub(r"\b(?:[\w$]+\.)*get([A-Z]\w*)\(\s*\)", lambda mm: mm.group(1)[0].lower() + mm.group(1)[1:], t)
    t = re.sub(r"\b(?:(?:this|self|[A-Za-z_$][\w$]*)(?:\?)?\.)+(?=[A-Za-z_$])", "", t)
    t = re.sub(r"[A-Za-z_$][\w$]*", lambda mm: _snake(mm.group(0)), t)
    return re.sub(r"\s+", " ", t).strip()


def _formula(r: dict) -> tuple[str, str]:
    f = pairs.formula_of(r)
    if not f:
        return "", ""
    body, rnd = pairs._unround(pairs._norm(f))
    body = _names(body).replace(" ", "")
    while True:     # brackets around one name, number or aggregate are left from putting the inputs in
        new = re.sub(r"(?<![\w$])\(((?:[A-Z]+\([^()]*\))|-?\d+(?:\.\d+)?|[A-Za-z_$][\w$]*)\)", r"\1", body)
        if new == body:
            return body, rnd
        body = new


def _conds(text: str) -> list[str]:
    """The conditions of a WHERE text (top-level AND), guards left out."""
    out, depth, cur = [], 0, ""
    for tok in re.split(r"(\(|\)|\s+AND\s+)", text):
        if tok == "(":
            depth += 1
        elif tok == ")":
            depth -= 1
        if depth == 0 and re.fullmatch(r"\s+AND\s+", tok or ""):
            out.append(cur)
            cur = ""
        else:
            cur += tok or ""
    out.append(cur)
    return [c.strip() for c in out if c.strip() and not GUARD.search(c.strip())]


def canon(m: Map, vid: str, recs: dict | None = None) -> dict | None:
    """The value's record in normal form: {value, at, rung, formula, round, shape, clauses: ["kind: text"], code: {clause:
    code_hash}, cites: {clause: at}, in_code: reason}. None when the map has no record of it."""
    recs = recs if recs is not None else {r["of"]: r for r in m.records if r.get("of")}
    r = recs.get(vid)
    t = m.things.get(vid)
    if r is None or t is None:
        return None
    body, rnd = _formula(r)
    out: list[str] = []
    code: dict[str, str] = {}
    cites: dict[str, str] = {}

    def put(kind: str, text: str, c: dict | None = None) -> None:
        text = text.strip()
        if not text:
            return
        key = f"{kind}: {text[:200]}"
        if key not in out:
            out.append(key)
        if c is not None and c.get("code_hash"):
            code.setdefault(key, c["code_hash"])
        if c is not None and c.get("at"):
            cites.setdefault(key, c["at"])
    if body:
        out.append(f"formula: {body}")
        cites[out[-1]] = r.get("at") or t.get("at", "")
    if rnd:
        out.append(f"round: {rnd}")
        cites[out[-1]] = r.get("at") or t.get("at", "")
    name_at: dict[str, str] = {}     # a name of the formula -> the line that reads it (an input's or a clause's)
    for x in [i for i in r.get("inputs") or [] if isinstance(i, dict)] + [c for c in r.get("clauses") or [] if c.get("c") == "measure"]:
        for n in _idents(_names(str(x.get("from") or x.get("expr") or "").split(" WHERE ")[0])):
            if x.get("at"):
                name_at.setdefault(n, x["at"])
    for i in r.get("inputs") or []:
        if isinstance(i, dict) and " WHERE " in (i.get("from") or ""):
            w = re.sub(r"\s+from\s+-?\d+(?:\.\d+)?$", "", i["from"].split(" WHERE ", 1)[1])
            for cond in _conds(w):
                put("where", _names(cond), i)
    reason = ""
    for c in r.get("clauses") or []:
        k = c.get("c")
        if k == "where":
            for cond in _conds(str(c.get("expr") or "")):
                put("where", _names(cond), c)
        elif k == "when":
            put("when", _names(c.get("expr")) + (f" -> {_names(c['then'])}" if c.get("then") else ""), c)
        elif k in ("per", "having", "order", "limit"):
            put(k, _names(c.get("expr")), c)
        elif k == "from":
            src = _snake(str(c.get("cte") or c.get("as") or (m.things.get(c.get("store", "")) or {}).get("name")
                             or c.get("expr") or "").split(".")[-1])
            put("from", src, c)
            for ic in c.get("clauses") or []:       # a query read through a function: its filters and groups count too
                if ic.get("c") in ("where", "per", "having", "limit"):
                    for cond in (_conds(str(ic.get("expr") or "")) if ic["c"] == "where" else [str(ic.get("expr") or "")]):
                        put(ic["c"], f"{src}: {_names(cond)}", ic)
        elif k == "join":
            put("from", _snake(str((m.things.get(c.get("store", "")) or {}).get("name") or c.get("as") or "").split(".")[-1]), c)
        elif k == "helper":
            put("uses", _snake(re.split(r"[#.]", str(c.get("unit") or ""))[-1]), c)
        elif k == "lookup":
            put("lookup", f"{_names(c.get('name'))} = {_names(c.get('expr'))}"[:200], c)
        elif k == "step":
            put("step", str(c.get("says") or ""), c)
        elif k == "in_code":
            reason = str(c.get("why") or "computed in code")[:160] + f" ({c.get('at', '')})"
    for row in r.get("rows") or []:
        put("row", " AND ".join(_names(w) for w in row.get("when") or []) + f" -> {_names(row.get('then'))}", row)
    if r.get("default"):
        put("default", _names(r["default"].get("then")), r["default"])
    if not body and not out:
        reason = reason or "no clause"
    shape = pairs._shape(pairs._unround(pairs._norm(pairs.formula_of(r)))[0]) if body else ""
    return {"value": vid, "name": t.get("name") or vid, "at": t.get("at", ""), "rung": r.get("rung", 1), "formula": body,
            "round": rnd, "shape": shape, "clauses": out, "code": code, "cites": cites, "name_at": name_at,
            "in_code": reason if r.get("rung", 1) >= 3 or not out else ""}


def digest(clauses: list[str]) -> str:
    return hashlib.sha256(json.dumps(sorted(clauses)).encode()).hexdigest()[:16]


# ---- the verdict rule ---------------------------------------------------------------------------------------------------

def _split(clauses: list[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for c in clauses:
        k, _, text = c.partition(": ")
        out.setdefault(k, []).append(text)
    return out


def _idents(f: str) -> list[str]:
    return [n for n in re.findall(r"[A-Za-z_$][\w$]*", f) if n not in KEYWORDS]


def _short(text: str, n: int = 60) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def _line(at: str) -> str:
    return f" (:{at.rsplit(':', 1)[-1]})" if at and ":" in at else ""


def differences(defn: list[str], place: list[str], defn_code: dict | None = None, place_code: dict | None = None,
                cites: dict | None = None) -> list[str]:
    """Only what differs between the definition's clauses and a place's, in a few words each; [] when they agree.
    A clause whose text differs but whose code is the same (the same code_hash) is the same clause, reworded. `cites`:
    the place's lines by clause and by name, put after the difference."""
    cites = cites or {}
    same_code = {v for v in (defn_code or {}).values()} & {v for v in (place_code or {}).values()}
    reworded = {c for c, h in (defn_code or {}).items() if h in same_code} | {c for c, h in (place_code or {}).items() if h in same_code}
    d, p = _split([c for c in defn if c not in reworded]), _split([c for c in place if c not in reworded])
    out: list[str] = []
    df, pf = (d.get("formula") or [""])[0], (p.get("formula") or [""])[0]
    if df and pf and df != pf:
        if pairs._shape(df) == pairs._shape(pf) and len(_idents(df)) == len(_idents(pf)):
            seen = []
            for a, b in zip(_idents(df), _idents(pf)):
                if a != b and (b, a) not in seen:
                    seen.append((b, a))
            out += [f"reads {b}{_line(cites.get(b, ''))} where the definition reads {a}" for b, a in seen] or [f"formula {_short(pf)}; definition {_short(df)}"]
        else:
            out.append(f"formula {_short(pf)}; definition {_short(df)}")
    elif df and not pf:
        out.append(f"no formula; definition {_short(df)}")
    elif pf and not df:
        out.append(f"formula {_short(pf)}; the definition has none")
    dr, pr = (d.get("round") or [""])[0], (p.get("round") or [""])[0]
    if dr != pr:
        out.append(f"{pr or 'no rounding'}{_line(cites.get('round: ' + pr, '')) if pr else ''}; definition {dr or 'no rounding'}")
    for k in sorted(set(d) | set(p)):
        if k in ("formula", "round"):
            continue
        if k not in KINDS_ALWAYS and not (d.get(k) and p.get(k)):
            continue        # a source or helper on one side only: a page reads a response, a server a store
        lacks = [x for x in d.get(k, []) if x not in p.get(k, [])]
        extra = [x for x in p.get(k, []) if x not in d.get(k, [])]
        w = WORD.get(k, k)
        for a in list(lacks):     # the same name on the left, another expression
            lead = (_idents(a) or [""])[0]
            other = next((b for b in extra if lead and (_idents(b) or [""])[0] == lead), None)
            if other is not None:
                out.append(f"{w} {_short(other, 50)}{_line(cites.get(k + ': ' + other, ''))}; definition {_short(a, 50)}")
                lacks.remove(a)
                extra.remove(other)
        out += [f"lacks {w} {_short(x, 50)}" for x in lacks] + [f"extra {w} {_short(x, 50)}{_line(cites.get(k + ': ' + x, ''))}" for x in extra]
    return out


def in_form(defn: dict, place: dict | None) -> dict | None:
    """The place in the form the definition was stored in: a definition is never compared with clauses its form did not
    have (a newer normal form is not a change of the code)."""
    if place is None or int(defn.get("form") or 1) >= FORM:
        return place
    cl = [c for c in place["clauses"] if not NESTED.match(c)]
    return {**place, "clauses": cl}


def verdict(defn: dict, place: dict | None) -> tuple[str, list[str]]:
    """("conforms" | "departs" | "cannot tell", what differs or why not). `defn` is the stored definition (clauses,
    code); `place` the place's current normal form, or None when the map has no record of it."""
    place = in_form(defn, place)
    if place is None:
        return "cannot tell", ["no record of this place in the map"]
    if place.get("in_code"):
        return "cannot tell", [f"computed in code: {place['in_code']}"]
    diffs = differences(defn["clauses"], place["clauses"], defn.get("code"), place.get("code"),
                        {**place.get("name_at", {}), **place.get("cites", {})})
    return ("departs", diffs) if diffs else ("conforms", [])


def own_state(defn: dict, current: dict | None) -> tuple[str, list[str]]:
    """The defined value's own code against what was accepted: ("accepted" | "changed since accepted" | "not in the map",
    differences, the current code first). The stored definition is never replaced here."""
    current = in_form(defn, current)
    if current is None:
        return "not in the map", []
    if digest(current["clauses"]) == defn["hash"]:
        return "accepted", []
    if current.get("in_code"):
        return "cannot tell", [f"computed in code: {current['in_code']}"]
    diffs = differences(defn["clauses"], current["clauses"], defn.get("code"), current.get("code"),
                        {**current.get("name_at", {}), **current.get("cites", {})})
    return ("changed since accepted", [d.replace("definition", "accepted") for d in diffs]) if diffs else ("accepted", [])


# ---- places --------------------------------------------------------------------------------------------------------------

def _file(m: Map, vid: str) -> str:
    return (m.things.get(vid) or {}).get("at", "").rsplit(":", 1)[0]


def _qualifies(shape: str) -> bool:
    lits = [x for x in re.findall(r"(?<![\w.])\d+(?:\.\d+)?", shape) if x not in ("0", "1", "2")]
    return bool(shape) and bool(pairs.AGG_RX.search(shape) or lits) and shape.count("_") >= 2


def places(m: Map, defn: dict, recs: dict | None = None) -> list[str]:
    """Other values that work out the defined one: linked `same_value` to it, or of the definition's formula shape."""
    vid = defn["value"]
    out = [l["to"] if l["from"] == vid else l["from"] for l in m.links
           if l["type"] == "same_value" and vid in (l["from"], l["to"])]
    shape = defn.get("shape") or ""
    if _qualifies(shape):
        recs = recs if recs is not None else {r["of"]: r for r in m.records if r.get("of")}
        mine = _file(m, vid)
        for r in m.records:
            o = r.get("of")
            if not o or o == vid or o in out or r.get("form") not in ("money", "number") or _file(m, o) == mine:
                continue
            f = pairs.formula_of(r)
            if f and pairs._shape(pairs._unround(pairs._norm(f))[0]) == shape:
                out.append(o)
    return [o for o in dict.fromkeys(out) if o in m.things]


# ---- the store -----------------------------------------------------------------------------------------------------------

def store_for(root: Path, out: Path | None, directory: Path | None = None):
    from .. import learnings
    return learnings.Store(root, out, directory=directory)


def stored(e: dict) -> dict | None:
    d = ((e.get("value") or {}).get("definition")) if isinstance(e.get("value"), dict) else None
    if not d:
        return None
    return {**d, "id": e["id"], "basis": e["basis"], "by": e["by"], "when": (e.get("created") or "")[:10], "updated": e.get("created") or "",
            "status": e["status"]}


def definitions(store) -> list[dict]:
    """The definitions in the store (not retired), newest first."""
    got = [stored(e) for e in store.entries() if e.get("kind") == "decision" and e.get("status") != "retired"]
    got = sorted((d for d in got if d), key=lambda d: (d["basis"] == "user", d["updated"]), reverse=True)
    seen: set[str] = set()
    out = []
    for d in got:       # one per value and per name: a person's newest; an agent's proposal is shown beside it
        keys = {d["value"], "name:" + d["name"].lower()}
        if d["basis"] == "user" and keys & seen:
            continue
        if d["basis"] == "user":
            seen |= keys
        out.append(d)
    return out


def _about(vid: str) -> list[str]:
    path, _, name = vid.split(":", 1)[-1].partition("#")
    path = path.split("/", 1)[-1] if "/" in path else path
    name = re.sub(r"[^A-Za-z0-9_.$-]+", "_", name).strip("_")[:120] or "value"
    return [f"symbol:{path}#{name}"]


def define(m: Map, store, vid: str, *, name: str = "", by: str, basis: str = "user", source: dict | None = None) -> tuple[dict, list[str]]:
    """Accept value `vid`'s current record as the definition. Returns (entry, ids of definitions it replaced). Raises
    ValueError when the map has no usable record of it."""
    from .. import learnings
    c = canon(m, vid)
    if c is None:
        raise ValueError(f"no record of {vid} in the map")
    if c["in_code"]:
        raise ValueError(f"{vid} is computed in code ({c['in_code']}): no clauses to define")
    group = set(places(m, {"value": vid, "shape": c["shape"]})) | {vid}
    name = re.sub(r"\s+", " ", name or "").strip()[:80] or _plain(c["name"])
    old = [d for d in definitions(store) if d["value"] in group or d.get("name", "").lower() == name.lower()]
    value = learnings.clean_definition({"definition": {
        "value": vid, "name": name, "clauses": c["clauses"], "hash": digest(c["clauses"]), "code": c["code"],
        "shape": c["shape"], "at": c["at"], "commit": _commit_of(m, vid), "form": FORM}})
    if value is None:
        raise ValueError("the definition could not be stored (its clauses were refused)")
    text = f"The definition of {name}: {defn_text(value['definition'])} ({c['at']})"
    e, _ = store.add(kind="decision", about=learnings.parse_about(_about(vid)), text=text, value=value, basis=basis, by=by,
                     source={"rule": "arch_define", **(source or {})}, title=f"Definition: {name}"[:80], scope="code",
                     why="accepted as the definition", checked=True)
    if basis != "user":         # an agent's proposal replaces nothing until a person accepts it
        return e, [d["id"] for d in old]
    for d in old:
        store.retire(d["id"], by=by, why=f"replaced by {e['id']}", superseded_by=e["id"], action="superseded")
    return e, [d["id"] for d in old]


def _plain(name: str) -> str:
    leaf = re.split(r"[.#]", name)[-1]
    return " ".join(re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", leaf).replace("_", " ").lower().split())


def _commit_of(m: Map, vid: str) -> str:
    repo = vid.split(":", 1)[-1].split("/", 1)[0]
    for r in m.product.get("repos") or []:
        if r.get("repo") == repo:
            return str(r.get("commit") or "")[:40]
    return (m.commit or "")[:40]


def mark(store, d: dict, state: str) -> None:
    """The store says what conform found: stale "changed since accepted" on a change, active again when the code is back."""
    want = "stale" if state != "accepted" else "active"
    if d["status"] == want:
        return
    try:
        store.revise(d["id"], by="codecop", why=state, action="stale" if want == "stale" else "restored", status=want,
                     stale_why="changed-since-accepted" if want == "stale" else None)
    except Exception:       # noqa: BLE001 -- a store that cannot be written: the report still says it
        pass


# ---- what people and agents see --------------------------------------------------------------------------------------------

def _cite(m: Map, vid: str) -> str:
    return (m.things.get(vid) or {}).get("at", "") or "?"


def head_line(d: dict, state: str, diffs: list[str]) -> str:
    who = "accepted" if d["basis"] == "user" else f"{d['basis']}, not accepted"
    s = f"{d['name']}  {who} by {d['by'].split(':', 1)[-1]} {d['when']}  {d['id']}"
    if state == "changed since accepted":
        s += f"  changed since accepted: {'; '.join(diffs[:3])}; accept again (`arch define`) or put the code back"
    elif state == "not in the map":
        s += "  the defined value is no longer in the map"
    return s


def defn_text(d: dict) -> str:
    sp = _split([c for c in d["clauses"] if not NESTED.match(c)])     # a query's own filters: one level down
    bits =[x for x in (sp.get("formula") or [""])[:1] + (sp.get("round") or []) if x]
    bits += [f"{WORD.get(k, k)} {x}" for k in ("where", "when", "per", "row") for x in sp.get(k, [])[:3]]
    return _short("; ".join(bits) or "; ".join(d["clauses"][:3]), 140)


def conform(m: Map, store, value: str = "", write: bool = True) -> list[dict]:
    """Per definition: its own state, and each place's verdict. [{def, state, diffs, places: [{value, verdict, diffs, at}]}]"""
    recs = {r["of"]: r for r in m.records if r.get("of")}
    out = []
    for d in definitions(store):
        if value and value.lower() not in (d["value"].lower(), d["name"].lower()) and not d["value"].lower().endswith(value.lower()):
            continue
        cur = canon(m, d["value"], recs)
        state, diffs = own_state(d, cur)
        if write:
            mark(store, d, state)
        rows = []
        for p in places(m, d, recs):
            v, why = verdict(d, canon(m, p, recs))
            rows.append({"value": p, "verdict": v, "diffs": why, "at": _cite(m, p), "name": (m.things.get(p) or {}).get("name", p)})
        out.append({"def": d, "state": state, "diffs": diffs, "places": rows, "at": _cite(m, d["value"]) if cur else d.get("at", "")})
    return out


def conform_lines(m: Map, store, value: str = "", write: bool = True) -> list[str]:
    got = conform(m, store, value, write)
    if not got:
        return [f"No definition{' of ' + value if value else ''}. `codecop arch questions` lists values worked out in several ways."]
    lines = []
    for g in got:
        d = g["def"]
        lines.append(head_line(d, g["state"], g["diffs"]))
        lines.append(f"  definition  {defn_text(d)}  {g['at']}")
        if not g["places"]:
            lines.append("  no other place found that works out this value")
        for p in g["places"]:
            lines.append(f"  {p['verdict']:<12}{p['name']}" + (f": {'; '.join(p['diffs'])}" if p["diffs"] else "") + f"  {p['at']}")
    return lines


def definitions_lines(m: Map | None, store) -> list[str]:
    ds = definitions(store)
    if not ds:
        return ["No definitions. `codecop arch define VALUE` accepts a value's record as one."]
    recs = {r["of"]: r for r in m.records if r.get("of")} if m else {}
    out = []
    for d in ds:
        state, diffs = own_state(d, canon(m, d["value"], recs)) if m else ("", [])
        st = state if state != "accepted" else ("accepted" if d["basis"] == "user" else f"{d['basis']}, not accepted")
        out.append(f"{d['name']}  {defn_text(d)}  {st}{': ' + '; '.join(diffs[:2]) if diffs else ''}  {d['id']}  {d.get('at', '')}")
    return out


def lead_lines(m: Map, store, vids: list[str], words: str = "") -> list[str]:
    """For `before`: the definitions that cover these values (the value itself or one of its places), or whose clauses
    name the column or function asked about; each with the state of the place being edited. At most 2."""
    defs = definitions(store)
    if not defs:
        return []
    recs = {r["of"]: r for r in m.records if r.get("of")}
    word = re.split(r"[.#]", words.strip())[-1] if words.strip() and " " not in words.strip() else ""
    rx = re.compile(rf"(?<![\w$]){re.escape(_snake(word))}(?![\w$])") if word else None
    out = []
    for d in defs:
        ps = places(m, d, recs)
        hit = [v for v in vids if v == d["value"] or v in ps]
        if not hit and rx is not None and (any(rx.search(c) for c in d["clauses"]) or rx.search(_snake(_plain(d["value"]).replace(" ", "_")))):
            hit = [d["value"]]
        if not hit:
            continue
        state, diffs = own_state(d, canon(m, d["value"], recs))
        out.append(f"definition {d['name']}: {defn_text(d)}  ({'accepted' if d['basis'] == 'user' else d['basis']} {d['id']})")
        for v in hit[:2]:
            if v == d["value"]:
                out.append(f"  this is the defined place: {state}" + (f": {'; '.join(diffs[:2])}" if diffs else "")
                           + f"  {_cite(m, v)}")
            else:
                st, why = verdict(d, canon(m, v, recs))
                out.append(("  this place conforms to the definition" if st == "conforms" else f"  this place {st}"
                            + (f": {'; '.join(why[:2])}" if why else "")) + f"  {_cite(m, v)}")
        others = [p for p in ps if p not in hit]
        if others:
            vs = [verdict(d, canon(m, p, recs))[0] for p in others]
            out.append(f"  {len(others)} other place{'s' if len(others) != 1 else ''} (arch_conform): " + ", ".join(f"{vs.count(s)} {s}" for s in ("conforms", "departs", "cannot tell") if vs.count(s)))
        if len(out) >= 6:
            break
    return out


# ---- questions: which is the definition? -----------------------------------------------------------------------------------

def _components(m: Map) -> list[list[str]]:
    adj: dict[str, set[str]] = {}
    for l in m.links:
        if l["type"] == "same_value":
            adj.setdefault(l["from"], set()).add(l["to"])
            adj.setdefault(l["to"], set()).add(l["from"])
    seen, out = set(), []
    for v in sorted(adj):
        if v in seen:
            continue
        comp, todo = [], [v]
        while todo:
            x = todo.pop()
            if x in seen:
                continue
            seen.add(x)
            comp.append(x)
            todo += sorted(adj.get(x, ()))
        out.append(sorted(comp))
    return out


def _business_name(m: Map, vids: list[str]) -> str:
    words = [_plain((m.things.get(v) or {}).get("name") or v).split() for v in vids]
    count: dict[str, int] = {}
    for ws in words:
        for w in set(ws):
            count[w] = count.get(w, 0) + 1
    common = [w for w in max(words, key=lambda ws: sum(count[w] for w in ws)) if count[w] * 2 >= len(vids)]
    return " ".join(dict.fromkeys(common)) or " ".join(words[0])


def questions(m: Map) -> list[dict]:
    """One question per group of places that work out the same value in two or more ways, for the loose-ends list."""
    recs = {r["of"]: r for r in m.records if r.get("of")}
    shown: dict[str, set[str]] = {}         # value -> entry points that show or use it (a page holding it counts)
    page_at = {e["at"].rsplit(":", 1)[0]: e["id"] for e in m.of_type("entry") if e.get("kind") == "page" and e.get("at")}
    for e in m.of_type("entry"):
        for v in e.get("logic") or []:
            shown.setdefault(v, set()).add(e["id"])
    callers: dict[str, set[str]] = {}
    for l in m.links:
        if l["type"] == "calls" and (m.things.get(l["from"]) or {}).get("kind") == "page":
            callers.setdefault(l["to"], set()).add(l["from"])
    out = []
    for comp in _components(m):
        forms: dict[str, list[str]] = {}
        canons = {}
        for v in comp:
            c = canon(m, v, recs)
            if c is None or c["in_code"]:
                continue
            canons[v] = c
            forms.setdefault(digest(c["clauses"]), []).append(v)
        if len(canons) < 2 or len(forms) < 2:
            continue
        ents = set()
        for v in canons:
            ents |= shown.get(v, set())
            if _file(m, v) in page_at:
                ents.add(page_at[_file(m, v)])
        pages = {p for e in ents for p in callers.get(e, ())} | {e for e in ents if (m.things.get(e) or {}).get("kind") == "page"}
        name = _business_name(m, list(canons))
        ways = sorted(forms.values(), key=lambda vs: (-len(vs), vs[0]))
        choices = [{"value": vs[0], "places": len(vs), "text": defn_text({"clauses": canons[vs[0]]["clauses"]}),
                    "at": _cite(m, vs[0])} for vs in ways]
        out.append({"key": "define:" + comp[0], "kind": "which is the definition", "name": name, "entries": len(ents | pages),
                    "calls": 0, "at": choices[0]["at"], "covers": sorted(canons), "choices": choices,
                    "ask": f"{len(canons)} places work out {name} in {len(forms)} ways. Which is the definition?"})
    return out


def open_questions(m: Map, store) -> list[dict]:
    """The map's questions, a definition question left out once one of its places is defined."""
    defined = set()
    recs = {r["of"]: r for r in m.records if r.get("of")}
    for d in definitions(store):
        defined |= {d["value"], *places(m, d, recs)}
    return [q for q in m.product.get("loose_ends") or [] if not (q.get("kind") == "which is the definition" and set(q["covers"]) & defined)]


def question_lines(qs: list[dict]) -> list[str]:
    out = []
    for i, q in enumerate(qs, 1):
        out.append(f"{i}. {q['ask']}  {q.get('at') or ''}")
        for j, c in enumerate(q.get("choices") or []):
            out.append(f"   {chr(97 + j)}) {c['text']}  ({c['places']} place{'s' if c['places'] != 1 else ''})  {c['at']}")
    return out


# ---- the diff check ----------------------------------------------------------------------------------------------------------

def run_touched(m: Map, inv: dict, src, settings: dict, runner=None, answers=None, log=print, ranges: dict | None = None) -> dict:
    """reduce.run for the functions a change touches only (`ranges`: {file: [(first, last)]} on this side): the values
    whose function overlaps a changed range, the helpers they call and their callers. Other in-code values are left out
    of this map on both sides of the change, so they are not compared (and not paid for: the stored answers are keyed by
    the numbered lines, so a line added above a function asks it again)."""
    from . import reduce
    lad = reduce.Ladder(m, inv, src, settings, runner, answers, log)
    lad.index()
    lad.collect()
    hit = lambda f: any(a <= f.hi and f.lo <= b for a, b in (ranges or {}).get(f.file, []))      # noqa: E731
    keep = [(v, h) for v, h in lad.values if hit(v.func)]
    names = {(v.func.file, v.func.lo) for v, _ in keep}
    for v, _ in list(keep):
        for h in v.helpers:
            hf = lad.func(h, v.func.file)
            if hf is not None and (hf.file, hf.lo) not in names:
                names.add((hf.file, hf.lo))
                keep += [(x, True) for x, hh in lad.values if (x.func.file, x.func.lo) == (hf.file, hf.lo)]
    lad.values = keep
    keys = {lad._fkey(v.func) for v, _ in keep}
    lad.callers = [c for c in lad.callers if c[1] in keys]
    if runner is not None:
        lad.reduce("sonnet")
        lad.check()
        if settings.get("retry", True):
            lad.retry()
    else:
        lad._todo_by_func()
    shares = lad.to_map()
    if answers is not None:
        answers.save()
    return {**shares, **lad.stats, "cost_usd": round(lad.stats["cost_usd"], 4)}


def not_read(m: Map) -> int:
    """Values whose steps the model did not answer (a budget cut): rerun to resume from the stored answers."""
    cut = ("not answered", "second read gave no answer")
    return sum(1 for r in m.records if r.get("of") and any(c.get("c") == "in_code" and any(x in str(c.get("why")) for x in cut)
                                                           for c in r.get("clauses") or []))

HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def hunks(root: Path, base: str, head: str | None) -> dict[str, dict[str, list[tuple[int, int]]]]:
    """{file: {"old": [(a, b)], "new": [(a, b)]}} of `git diff -U0 base head` (head None: the working tree)."""
    args = ["git", "-C", str(root), "diff", "-U0", "--no-color", "--no-ext-diff", "-M", base] + ([head] if head else []) + ["--", "."]
    text = subprocess.run(args, capture_output=True, text=True, check=True).stdout
    out: dict[str, dict] = {}
    old = new = ""
    for line in text.splitlines():
        if line.startswith("--- "):
            old = line[6:] if line.startswith("--- a/") else ""
        elif line.startswith("+++ "):
            new = line[6:] if line.startswith("+++ b/") else ""
        else:
            mm = HUNK.match(line)
            if mm:
                a, b = int(mm.group(1)), int(mm.group(2) or 1)
                c, n = int(mm.group(3)), int(mm.group(4) or 1)
                if old:         # a pure insertion or deletion: the lines on both sides of it
                    out.setdefault(old, {"old": [], "new": []})["old"].append((a, a + b - 1) if b else (a, a + 1))
                if new:
                    out.setdefault(new, {"old": [], "new": []})["new"].append((c, c + n - 1) if n else (c, c + 1))
    return out


def _cited(m: Map, vid: str, recs: dict) -> list[tuple[str, int, int]]:
    r = recs.get(vid) or {}
    ats = [(m.things.get(vid) or {}).get("at", ""), r.get("at", "")]
    ats += [c.get("at", "") for c in r.get("clauses") or []] + [i.get("at", "") for i in r.get("inputs") or [] if isinstance(i, dict)]
    out = []
    for a in ats:
        mm = re.match(r"(?:[\w.-]+:)?(.+):(\d+)(?:-(\d+))?$", a or "")
        if mm:
            out.append((mm.group(1), int(mm.group(2)), int(mm.group(3) or mm.group(2))))
    return out


def touched(m: Map, hk: dict, side: str) -> set[str]:
    """Values whose cited lines a hunk of this side changes."""
    recs = {r["of"]: r for r in m.records if r.get("of")}
    out = set()
    for vid in recs:
        for f, a, b in _cited(m, vid, recs):
            if any(a <= y and x <= b for x, y in (hk.get(f) or {}).get(side, [])):
                out.add(vid)
                break
    return out


def _read_unchanged(c: dict | None, hk: dict, side: str) -> dict | None:
    """The normal form without the model-read clauses (those with a code_hash) whose lines the change does not touch:
    a function the change touches is read again, and a sentence about an unchanged line may come back worded otherwise
    or not at all. That is the model, not the code."""
    if c is None:
        return None

    def touched_at(at: str) -> bool:
        mm = re.match(r"(?:[\w.-]+:)?(.+):(\d+)(?:-(\d+))?$", at or "")
        if not mm:
            return True
        a, b = int(mm.group(2)), int(mm.group(3) or mm.group(2))
        return any(a <= y and x <= b for x, y in (hk.get(mm.group(1)) or {}).get(side, []))
    keep = [x for x in c["clauses"] if x not in c.get("code", {}) or touched_at(c.get("cites", {}).get(x, ""))]
    return {**c, "clauses": keep}


def after(base_m: Map, head_m: Map, store, hk: dict) -> tuple[list[dict], dict]:
    """The change against the definitions: [{kind, flag, name, text, at}], and counts. kind: changed (a defined value's own
    record), departs (a place that conformed, or departs another way), new place, conforms (now), gone. `flag`: the
    lines that fail the check."""
    rb = {r["of"]: r for r in base_m.records if r.get("of")}
    rh = {r["of"]: r for r in head_m.records if r.get("of")}
    tb, th = touched(base_m, hk, "old"), touched(head_m, hk, "new")
    rows: list[dict] = []
    defs = definitions(store)
    for d in defs:
        cb, ch = canon(base_m, d["value"], rb), canon(head_m, d["value"], rh)
        sb, _ = own_state(d, cb)
        sh, why = own_state(d, ch)
        if ch is not None and cb is not None and (ch["in_code"] or cb["in_code"]) and digest(ch["clauses"]) != digest(cb["clauses"]):
            rows.append({"kind": "cannot tell", "flag": False, "name": d["name"], "at": _cite(head_m, d["value"]),
                         "text": f"the defined {d['name']} changed and cannot be compared: {(ch['in_code'] or cb['in_code'])[:100]}"})
        elif ch is not None and cb is not None and digest(ch["clauses"]) != digest(cb["clauses"]):
            ob, oh = _read_unchanged(cb, hk, "old"), _read_unchanged(ch, hk, "new")
            step = differences(ob["clauses"], oh["clauses"], cb.get("code"), ch.get("code"),
                               {**ch.get("name_at", {}), **ch.get("cites", {})})
            if step:
                rows.append({"kind": "changed", "flag": sh == "changed since accepted", "name": d["name"],
                             "text": f"the defined {d['name']} changed: {'; '.join(x.replace('definition', 'was') for x in step[:4])}"
                                     + (" (re-accept with `codecop arch define`, or fix the code)" if sh != "accepted" else "; matches the definition again"),
                             "at": _cite(head_m, d["value"])})
        elif sh == "not in the map" and sb != "not in the map":
            rows.append({"kind": "changed", "flag": True, "name": d["name"], "text": f"the defined {d['name']} is no longer in the map",
                         "at": d.get("at", "")})
        pb, ph = set(places(base_m, d, rb)), places(head_m, d, rh)
        for p in ph:
            vh, wh = verdict(d, canon(head_m, p, rh))
            name = (head_m.things.get(p) or {}).get("name", p)
            if p not in pb:
                rows.append({"kind": "new place", "flag": vh == "departs", "name": d["name"],
                             "text": f"{name} works out {d['name']}: {vh}" + (f": {'; '.join(wh[:3])}" if wh else ""), "at": _cite(head_m, p)})
                continue
            vb, wb = verdict(d, canon(base_m, p, rb))
            if (vb, wb) == (vh, wh):
                continue
            if vh == "departs":
                rows.append({"kind": "departs", "flag": True, "name": d["name"], "at": _cite(head_m, p),
                             "text": f"{name} {'now departs from' if vb != 'departs' else 'departs in another way from'} {d['name']}: {'; '.join(wh[:3])}"})
            else:
                rows.append({"kind": vh, "flag": False, "name": d["name"], "at": _cite(head_m, p),
                             "text": f"{name} {'now conforms to' if vh == 'conforms' else 'can no longer be compared with'} {d['name']}"
                                     + (f": {wh[0]}" if wh else "")})
        for p in sorted(pb - set(ph)):
            if p not in rh:
                rows.append({"kind": "gone", "flag": False, "name": d["name"], "at": _cite(base_m, p),
                             "text": f"{(base_m.things.get(p) or {}).get('name', p)} no longer in the map (was a place of {d['name']})"})
    return rows, {"files": len(hk), "values_touched": len(tb | th), "definitions": len(defs)}


def after_lines(rows: list[dict], counts: dict, head: str) -> list[str]:
    lines = [f"{head}: {counts['files']} files changed, {counts['values_touched']} values touched, {counts['definitions']} definitions"]
    for r in sorted(rows, key=lambda r: (not r["flag"], r["kind"], r["at"])):
        lines.append(f"{r['kind']:<10}  {r['text']}  {r['at']}")
    if not rows:
        lines.append("nothing departs from a definition")
    return lines
