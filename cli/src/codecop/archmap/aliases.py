"""One table under two names (parsed, no model).

A Prisma model mapped to another table name (`model A { ... @@map("B") }`) is one table: the code names it `A` (a
relation's type, a nested write) and the schema's table is `B`. When the map holds both as stores, the links, writers
and readers of `A` move to `B`, which keeps `A` in `also_named`.
"""

from __future__ import annotations

import re

from .model import Map


def prisma_maps(src) -> dict[str, str]:
    """Model name -> the table name it is mapped to, from Prisma schema files."""
    out: dict[str, str] = {}
    for f in src.files:
        if not f.endswith(".prisma"):
            continue
        model = ""
        for text in src.lines(f):
            mm = re.match(r"^\s*model\s+(\w+)\s*\{", text)
            if mm:
                model = mm.group(1)
                continue
            mm = re.match(r"""^\s*@@map\(\s*(?:name\s*:\s*)?["']([^"']+)["']""", text)
            if model and mm and mm.group(1) != model:
                out[model] = mm.group(1)
            if text.strip() == "}":
                model = ""
    return out


def apply(m: Map, src) -> dict:
    from . import base
    merged = 0
    for model, table in prisma_maps(src).items():
        a, b = base.store_id(m, model), base.store_id(m, table)
        if a == b or a not in m.things or b not in m.things:
            continue
        sa, sb = m.things[a], m.things[b]
        for fb in sa.get("filled_by") or []:
            if fb not in sb.setdefault("filled_by", []):
                sb["filled_by"].append(fb)
        for c in sa.get("columns") or []:
            if c not in sb.setdefault("columns", []):
                sb["columns"].append(c)
        sb.setdefault("also_named", []).append(sa["name"])
        for l in m.links:
            for k in ("from", "to"):
                if l.get(k) == a:
                    l[k] = b
        for t in m.things.values():
            if a in (t.get("reads") or []):
                t["reads"] = list(dict.fromkeys(b if x == a else x for x in t["reads"]))
            for eff in t.get("effects") or []:
                for k, v in list(eff.items()):
                    if v == a:
                        eff[k] = b
            if t.get("effects"):
                t["effects"] = [dict(x) for x in dict.fromkeys(tuple(sorted(e.items())) for e in t["effects"])]
            if a in (t.get("from") or []):
                t["from"] = list(dict.fromkeys(b if x == a else x for x in t["from"]))
        for r in m.records:
            for c in r.get("clauses") or []:
                if c.get("store") == a:
                    c["store"] = b
        seen, links = set(), []
        for l in m.links:
            key = (l["type"], l["from"], l["to"], l.get("at"))
            if key not in seen:
                seen.add(key)
                links.append(l)
        m.links = links
        m._link_keys = seen
        del m.things[a]
        merged += 1
    return {"merged_store_names": merged} if merged else {}
