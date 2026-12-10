"""The map as short text for a reader who is not in front of the page: its areas, one line per entry point, the values
it works out, and its coverage summary. `codecop arch digest` writes it as JSON; the console and its MCP tools read it.

Nothing here is worked out again: areas and lines are what areas.py and entrylines.py stored in the map, values are the
records' sentences (summarize.py), coverage is the map's own summary figures (coverage.py).
"""

from __future__ import annotations

from .model import Map

VERSION = 1


def _name(m: Map, tid: str) -> str:
    t = m.things.get(tid) or {}
    return str(t.get("name") or tid.rsplit("/", 1)[-1])


def build(m: Map, most_values: int = 400) -> dict:
    areas = []
    for a in (m.product.get("areas") or {}).get("areas") or []:
        lines = []
        for e in a.get("entries") or []:
            t = m.things.get(e) or {}
            ln = t.get("line") or {}
            row = {"entry": _name(m, e), "kind": t.get("kind") or "entry", "at": t.get("at") or ""}
            if ln.get("works_out"):
                row.update(takes=ln.get("takes") or "", works_out=ln["works_out"], goes=ln.get("goes") or "")
            elif ln.get("why"):
                row["no_line"] = ln["why"]
            lines.append(row)
        areas.append({"name": a.get("name") or "", "says": a.get("says") or "", "repo": a.get("repo") or "",
                      "by": a.get("found") or "folders", "tooling": bool(a.get("tooling")), "entries": len(a.get("entries") or []),
                      "lines": lines})
    values = []
    for r in m.records:
        v = r.get("of")
        if not v:
            continue
        sm = r.get("summary") or {}
        t = m.things.get(v) or {}
        values.append({"name": _name(m, v), "kind": t.get("kind") or "", "says": str(sm.get("says") or ""),
                       "found": sm.get("found") or ("read" if t.get("found") == "read" else "parsed"),
                       "in_code": t.get("found") == "read", "rung": r.get("rung", 1), "at": t.get("at") or r.get("at") or "",
                       "helper": bool(t.get("helper"))})
    # what a person asks about first: money, then values worked out in code with a sentence, then the rest
    values.sort(key=lambda x: (x["helper"], x["kind"] != "money", not x["says"], not x["in_code"], x["name"].lower()))
    cov = m.product.get("coverage") or {}
    summary = [{"label": x.get("label") or x.get("key"), "key": x.get("key"), "read": x.get("read", 0), "of": x.get("of", 0)}
               for x in (cov.get("whole") or {}).get("summary") or []]
    c = m.counts()
    return {"version": VERSION, "repo": m.repo, "commit": m.commit,
            "counts": {"entry_points": c.get("entry", 0), "stores": c.get("store", 0), "values": sum(1 for r in m.records if r.get("of")),
                       "values_in_code": sum(1 for x in values if x["in_code"]), "links": c.get("links", 0),
                       "lines": sum(1 for a in areas for x in a["lines"] if x.get("works_out")),
                       "areas": sum(1 for a in areas if not a["tooling"])},
            "areas_by": (m.product.get("areas") or {}).get("by") or ("purpose" if any(a["by"] == "read" for a in areas) else "folders"),
            "steps": m.product.get("steps") or [],
            "areas": areas, "values": values[:most_values], "values_total": len(values), "coverage": summary}
