"""Path profiles: an entry point (an HTTP route, a job, a consumer, a command) with everything it runs, from stored data
only (no model, no sandbox).

For each entry point: the statements it can reach through discovery's call graph (finders/graph.py, the hops cited at
their call lines), each statement's stored baseline (`<out>/<engine>/bench.json` outcomes over `baseline.json`, or the
reason it was not measured), the multipliers the code shows (a statement in a loop: the inventory's in_loop or a
loops.json member; a per-item helper or a refill loop on its hop path: the repeated-work listers' places; a timer that
calls the route: poll_requery; a list rebuilt per page or per search term on the path), and totals.

`codecop hunt --path "<entry point>"` gives one reading pass exactly that path (huntscope.py `mode: path`): the
functions on its hops are the scope, and the profile is in the prompt.

The multipliers are plain assumptions, said in the profile: a loop or per-item helper counts as `loop_x` executions,
a refill loop as `refill_x` rounds; a timer whose interval is not a literal as `polls_per_min`. An unmeasured statement
is estimated at the repository's median measured statement (one row when nothing was measured).
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path

SETTINGS = {"loop_x": 10, "refill_x": 4, "polls_per_min": 12, "depth": 6, "max_nodes": 3000}
LISTERS = ("poll_requery", "refill_loop", "fanout_reads", "per_request_rebuild", "search_fullscan")
ENGINES = ("clickhouse", "postgres", "mysql", "sqlite", "mongodb", "mssql", "oracle", "")
EVERY = re.compile(r"every\D{0,40}?(\d[\d_]*)\s*(ms|s)?")


def _json(p: Path):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def measurements(out_dir: Path) -> tuple[dict, dict]:
    """site id -> stored baseline {engine, finding, read_rows, ms, state, reason}; site id -> why not measured."""
    meas, why = {}, {}
    for eng in ENGINES:
        base = _json(Path(out_dir) / eng / "baseline.json")
        if not isinstance(base, dict):
            continue
        outs = (_json(Path(out_dir) / eng / "bench.json") or {}).get("outcomes") or {}
        for st in base.get("statements") or []:
            o = outs.get(st.get("finding")) or {}
            ev = o.get("evidence") or {}
            reason = o.get("reason") or st.get("reason") or ""
            rec = {"engine": eng or base.get("engine"), "finding": st.get("finding"), "state": o.get("state") or st.get("state"),
                   "reason": reason, "read_rows": ev.get("read_rows"), "ms": ev.get("duration_ms")}
            ok = rec["read_rows"] is not None and reason != "parameters_match_no_rows"
            for sid in st.get("site_ids") or []:
                sid = re.sub(r"-\d+$", "", sid)
                if ok:
                    meas.setdefault(sid, rec)
                else:
                    why.setdefault(sid, f"{rec['state']}: {reason or '-'}")
    return meas, why


class Profiles:
    """The call graph, the listers' places and the stored baselines, built once; `one(name)` profiles an entry point."""

    def __init__(self, root: Path, out_dir: Path, settings: dict | None = None):
        from . import finders
        from .finders import questions, repeat
        self.st = {**SETTINGS, **(settings or {})}
        self.ctx = finders.Ctx(Path(root), Path(out_dir))
        self.g = repeat.graph_of(self.ctx)
        if self.g is None:
            raise ValueError(self.ctx.notes.get("repeat") or "no call graph")
        self.places = []
        for c in LISTERS:
            spec = questions.CLASSES.get(c)
            if spec:
                self.places += list(spec["find"](self.ctx) or [])
        by_fn = defaultdict(list)
        for s in (self.ctx.inventory or {}).get("call_sites") or []:     # every statement, reads and writes, SQL known or not
            if s.get("is_test") or s.get("role") in ("migration", "test"):
                continue
            fn = self.g.ix.at_line(s["file"], int(s["line"]))
            if fn is not None:
                by_fn[fn.id].append(s)
        self.g.reads = by_fn
        self.meas, self.why = measurements(Path(out_dir))
        rows = sorted(m["read_rows"] for m in self.meas.values())
        self.median = rows[len(rows) // 2] if rows else 1
        self.loops = set()
        for eng in ENGINES:
            for pat in (_json(Path(out_dir) / eng / "loops.json") or {}).get("patterns") or []:
                self.loops |= {m.get("site_id") for m in pat.get("members") or []}
        self.place_fn = defaultdict(list)
        for p in self.places:
            fn = self.g.ix.at_line(p["path"], int(p["line"]))
            if fn is not None:
                self.place_fn[fn.id].append(p)
        self.entries = {e.name: e for e in self.g.entries if e.kind != "test" and e.targets}

    def names(self) -> list[str]:
        return sorted(self.entries)

    def one(self, name: str) -> dict | None:
        from .finders.graph import fmt_hops
        e = self.entries.get(name)
        if e is None:
            return None
        g, st = self.g, self.st
        stmts, seen, fns = [], set(), {}
        for f in e.targets:
            fns[f.id] = f
        for s, path in g.reach(e.targets, depth=st["depth"], max_nodes=st["max_nodes"]):
            for f in path:
                fns[f.id] = f
            if s.get("id") in seen:
                continue
            seen.add(s.get("id"))
            tags = ["loop"] if s.get("in_loop") or s.get("id") in self.loops else []
            cited = []
            for f in path:
                for p in self.place_fn.get(f.id, ()):
                    if p["class"] != "poll_requery":
                        tags.append(p["class"])
                        cited.append(f"{p['class']} at {p['path']}:{p['line']}")
            mult = 1
            if "loop" in tags or "fanout_reads" in tags:
                mult *= st["loop_x"]
            if "refill_loop" in tags:
                mult *= st["refill_x"]
            m = self.meas.get(s.get("id"))
            stmts.append({"at": f"{s['file']}:{s['line']}", "kind": s.get("statement") or "unknown",
                          "tables": (s.get("tables") or [])[:3], "tags": sorted(set(tags)), "cited": sorted(set(cited))[:3],
                          "mult": mult, "measured": m is not None, "read_rows": (m or {}).get("read_rows"),
                          "ms": (m or {}).get("ms"), "why_not": None if m else (self.why.get(s.get("id")) or "not in the baseline"),
                          "hops": fmt_hops(path, g)})
        polls = [p for p in self.places if p["class"] == "poll_requery" and f"calls {name} via" in " ".join(p["facts"])]
        every = None
        for p in polls:
            for fact in p["facts"]:
                mm = EVERY.search(fact)
                if mm:
                    v = int(mm.group(1).replace("_", ""))
                    every = v / 1000 if (mm.group(2) == "ms" or v >= 500) else v
        per_min = (60 / every if every else st["polls_per_min"]) if polls else 0
        reached = [f for f in fns.values() if not f.module]
        path_places = [p for f in reached for p in self.place_fn.get(f.id, ()) if p["class"] != "poll_requery"]

        def est(x):
            return ((x["read_rows"] or 0) if x["measured"] else self.median) * x["mult"]
        stmts.sort(key=lambda x: -est(x))
        return {"name": name, "kind": e.kind, "at": f"{e.file}:{e.line}", "statements": len(stmts),
                "repeated": sum(1 for x in stmts if x["mult"] > 1), "measured": sum(1 for x in stmts if x["measured"]),
                "rows_measured": sum((x["read_rows"] or 0) * x["mult"] for x in stmts if x["measured"]),
                "work_per_min": sum(est(x) for x in stmts) * (per_min or 1), "polled": bool(polls), "every_s": every,
                "polls": [f"{p['path']}:{p['line']}: {'; '.join(p['facts'][:2])}" for p in polls][:5],
                "places": [f"{p['class']} at {p['path']}:{p['line']} ({'; '.join(p['facts'][:1])})" for p in path_places][:12],
                "functions": sorted({(f.file, f.start, f.end, f.name) for f in reached}), "stmts": stmts,
                "assumptions": {"loop_x": st["loop_x"], "refill_x": st["refill_x"], "unmeasured_at_rows": self.median,
                                "polls_per_min_when_not_literal": st["polls_per_min"]}}


def text(p: dict, max_statements: int = 120) -> str:
    """The profile as the reading pass gets it."""
    out = [f"Entry point: `{p['name']}` ({p['kind']}, {p['at']}). It can reach {p['statements']} database statement(s); "
           f"{p['repeated']} run more than once per call by what the code shows; {p['measured']} of {p['statements']} have a "
           f"stored baseline from the sandbox (synthetic data at test size; the rest say why not)."]
    if p["polled"]:
        out.append(f"A timer calls this entry point" + (f" every {p['every_s']:g} s" if p["every_s"] else " (interval not a literal)")
                   + ": " + " | ".join(p["polls"]))
    if p["places"]:
        out.append("Repeated-work places on the path (a lister's, not checked): " + " | ".join(p["places"]))
    out.append("Statements, costliest estimate first (rows read in the baseline, x the multiplier; not measured: estimated):")
    for x in p["stmts"][:max_statements]:
        cost = f"{x['read_rows']:,} rows, {x['ms'] or 0:g} ms" if x["measured"] else f"not measured ({x['why_not']})"
        mult = f", x{x['mult']} ({', '.join(x['tags'])}{'; ' + '; '.join(x['cited']) if x['cited'] else ''})" if x["mult"] > 1 \
            else (f" ({', '.join(x['tags'])})" if x["tags"] else "")
        out.append(f"- `{x['at']}` {x['kind']} {', '.join(x['tables'])}: {cost}{mult}. Reached: {x['hops']}")
    if len(p["stmts"]) > max_statements:
        out.append(f"- ... {len(p['stmts']) - max_statements} more statement(s), cheaper by estimate, not listed")
    return "\n".join(out)


def scope(p: dict) -> dict:
    """A hunt scope (huntscope.py) of one path: every function on its hops, the profile text for the prompt."""
    import hashlib
    places: dict[str, list] = defaultdict(list)
    for f, a, b, name in p["functions"]:
        places[f].append([a, b, "on the path", name])
    for f in places:
        places[f].sort()
    body = text(p)
    return {"mode": "path", "entry_point": p["name"], "files": len(places), "code_places": len(places),
            "functions": len(p["functions"]), "places": dict(places), "profile": body,
            "key": hashlib.sha256(json.dumps([p["name"], places], sort_keys=True).encode()).hexdigest()[:16]}
