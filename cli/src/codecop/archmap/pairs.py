"""The same value worked out in two places, paired by parsing (no model): a first, narrow form of the "same value,
worked out differently" note.

Each money or number record is written as one formula: a page script's formula with its inputs put in (a running sum,
a literal), or a record's last measure with the measures it names put in (`amount + fee` with `amount = SUM(..)`,
`fee = 2.5`). Its shape is that formula with every name replaced and any rounding taken off. Two values in
different files pair when their shapes are equal and the shape holds an aggregate or a literal other than 0, 1, 2 (so
`a + b` never pairs). The pair says what differs: a rounding on one side, the names each side reads.
"""

from __future__ import annotations

import re

from .model import Map

AGG_RX = re.compile(r"\b(SUM|COUNT|AVG|MIN|MAX)\(", re.I)


def _expand(expr: str, names: dict[str, str], depth: int = 3) -> str:
    for _ in range(depth):
        new = re.sub(r"(?<![\w$.])([A-Za-z_$][\w$]*)(?![\w$(])", lambda mm: f"({names[mm.group(1)]})" if mm.group(1) in names else mm.group(1), expr)
        if new == expr:
            break
        expr = new
    return expr


def formula_of(r: dict) -> str:
    """One formula for a record, or "" when it has none."""
    if r.get("formula"):
        names = {}
        for i in r.get("inputs") or []:
            f = re.sub(r"\s+over\s+.*$|\s+from\s+0$", "", i.get("from") or "")
            if re.fullmatch(r"-?\d+(?:\.\d+)?|SUM\(.*\)", f):
                names[i["name"]] = f
        return _expand(r["formula"], names)
    cl = [c for c in r.get("clauses") or [] if c.get("c") == "measure"]
    if not cl:
        return ""
    names = {}
    for c in cl[:-1]:
        if c.get("as"):
            e = c.get("expr") or ""
            agg = (c.get("agg") or "expr") if c.get("found") == "read" else "expr"
            names[c["as"]] = f"{agg.upper()}({e})" if agg not in ("expr", "") else e
    last = cl[-1]
    agg = (last.get("agg") or "expr") if last.get("found") == "read" else "expr"
    e = last.get("expr") or ""
    return _expand(f"{agg.upper()}({e})" if agg not in ("expr", "") else e, names)


def _norm(f: str) -> str:
    f = re.sub(r"(\d)[FfDdLl]\b", r"\1", f)
    f = re.sub(r"\b(?:[\w$]+\.)*get([A-Z]\w*)\(\s*\)", lambda mm: mm.group(1)[0].lower() + mm.group(1)[1:], f)    # getters
    f = re.sub(r"\b(?:[A-Za-z_$][\w$]*\.)+([A-Za-z_$][\w$]*)", r"\1", f)                                          # o.x -> x
    return re.sub(r"\s+", "", f)


def _unround(f: str) -> tuple[str, str]:
    mm = re.fullmatch(r"ROUND\((.*),(\d+)\)", f, re.I)
    return (mm.group(1), f"ROUND(.., {mm.group(2)})") if mm else (f, "")


def _shape(f: str) -> str:
    f = re.sub(r"\(([A-Za-z_$][\w$]*)\)", r"\1", f)
    s = re.sub(r"(?<![\w$])(?!(?:SUM|COUNT|AVG|MIN|MAX|ROUND)\()[A-Za-z_$][\w$]*", "_", f)
    while True:
        new = re.sub(r"\((_)\)", r"\1", s)
        if new == s:
            return s
        s = new


def add(m: Map) -> int:
    """`same_value` links between values whose formulas have one shape."""
    things = m.things
    items = []
    for r in m.records:
        if not r.get("of") or r.get("form") not in ("money", "number") or r.get("rung", 3) >= 3:
            continue
        f = formula_of(r)
        if not f:
            continue
        body, rnd = _unround(_norm(f))
        shape = _shape(body)
        lits = [x for x in re.findall(r"(?<![\w.])\d+(?:\.\d+)?", shape) if x not in ("0", "1", "2")]
        if not (AGG_RX.search(shape) or lits) or shape.count("_") < 2:
            continue
        items.append((r["of"], (things.get(r["of"]) or {}).get("at", "").rsplit(":", 1)[0], shape, body, rnd))
    n = 0
    for i, (a, fa, sa, ba, ra) in enumerate(items):
        for b, fb, sb, bb, rb in items[i + 1:]:
            if sa != sb or fa == fb:
                continue
            na, nb = sorted(set(re.findall(r"[A-Za-z_$][\w$]*", ba)) - {"SUM", "COUNT"}), sorted(set(re.findall(r"[A-Za-z_$][\w$]*", bb)) - {"SUM", "COUNT"})
            differs = []
            if ra != rb:
                differs.append(f"{ra or 'no rounding'} vs {rb or 'no rounding'}")
            if na != nb:
                differs.append(f"reads {', '.join(x for x in na if x not in nb)} vs {', '.join(x for x in nb if x not in na)}")
            m.link({"type": "same_value", "from": a, "to": b, "shape": sa, "differs": differs, "found": "parsed",
                    "at": (things.get(a) or {}).get("at", "")})
            n += 1
    return n + by_name(m)


def _name_words(name: str) -> tuple[str, ...]:
    leaf = re.split(r"[.#]", name)[-1]
    leaf = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", leaf).lower()
    return tuple(w for w in re.split(r"[^a-z0-9]+", leaf) if w)


def _repo(tid: str) -> str:
    return tid.split(":", 1)[-1].split("/", 1)[0]


def by_name(m: Map) -> int:
    """Values of one name worked out in different repositories (`compute_total` in Python and Rust, `ComputeTotal` in
    Go, `compute_total_with_tax` a variant): the same value written again elsewhere. Paired when one function name's
    words (two or more) are the other's or lead it, and the records read at least one input name in common; the pair lists the steps one side has and the other lacks
    (helpers called, inputs read), never which is right."""
    recs = {r["of"]: r for r in m.records if r.get("of") and r.get("rung") and r.get("form") in ("money", "number")}
    words: dict[str, tuple] = {}
    for vid, r in recs.items():
        t = m.things.get(vid) or {}
        if t.get("type") != "value":
            continue
        w = _name_words(t.get("name") or vid)
        if len(w) >= 2:
            words[vid] = w
    n = 0

    def names(r: dict) -> tuple[set[str], set[str]]:
        helpers = {str(c.get("unit") or "").split("#")[-1].split(".")[-1] for c in r.get("clauses") or [] if c.get("c") == "helper"}
        reads = {_n for i in r.get("inputs") or [] for _n in [str(i.get("name") if isinstance(i, dict) else i)]}
        reads |= {w for c in r.get("clauses") or [] if c.get("c") != "helper"     # names read, not methods called
                  for w in re.findall(r"(?<![\w.])([A-Za-z_][A-Za-z0-9_]{3,})\b(?!\s*\()", str(c.get("expr") or ""))
                  if not w.isupper()}
        norm = lambda xs: {"_".join(_name_words(x)) for x in xs if x}       # noqa: E731
        return norm(helpers), norm(reads)
    vids = sorted(words)
    for i, a in enumerate(vids):
        for b in vids[i + 1:]:
            wa, wb = words[a], words[b]
            short, long_ = (wa, wb) if len(wa) <= len(wb) else (wb, wa)
            if _repo(a) == _repo(b) or long_[:len(short)] != short:
                continue        # one name, or one name and a variant of it (`compute_total_with_tax`)
            ha, ra = names(recs[a])
            hb, rb = names(recs[b])
            if not (ra & rb):
                continue
            differs = []
            if ha - hb or hb - ha:
                differs.append(f"steps only in {_repo(a)}: {', '.join(sorted(ha - hb)[:8]) or 'none'}; only in {_repo(b)}: {', '.join(sorted(hb - ha)[:8]) or 'none'}")
            if ra - rb or rb - ra:
                differs.append(f"reads only in {_repo(a)}: {', '.join(sorted(ra - rb)[:8]) or 'none'}; only in {_repo(b)}: {', '.join(sorted(rb - ra)[:8]) or 'none'}")
            m.link({"type": "same_value", "from": a, "to": b, "by": "name", "differs": differs, "found": "parsed",
                    "at": (m.things.get(a) or {}).get("at", "")})
            n += 1
    return n
