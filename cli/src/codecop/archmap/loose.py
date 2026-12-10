"""Loose ends of a map, and the few questions they lead to (parsed, no model).

What the connected repositories leave open:
- a store read and never written by connected code (a schema statement is not a writer); a store whose only writers
  are code no entry point is seen running (a script, a loop started at boot) is kept apart: what runs it?
- a store written and never read;
- a workflow started here that no connected code registers (no worker here);
- a call or a queue whose other end is not here (join.py marks those). A literal public host is an outside service,
  not asked; an address from an environment variable NAME asks for the repository that serves it; an address from a
  variable set at run time asks which service it is.
Stores of one name in several repositories count as one here; when the join has not proven them one store
(`same_as`), the loose end says so (`same_name_only`) and join.py asks.
Each loose end becomes one question for the owner, ranked by how many entry points depend on it: the readers of a store
nothing writes, the entry points that start the workflow or make the call. Stores read and never written whose names
share a first word are one question. One line each, with the line that shows it.
"""

from __future__ import annotations

import re
from collections import defaultdict

from .model import Map

NOT_A_FILL = {"ddl", "create", "alter", "drop", "truncate", "schema", "create_table", "comment"}
# the database's own catalogue (SQLite, Postgres information_schema, ClickHouse system.*), when the code does not define it
CATALOGUE = {"sqlite_master", "sqlite_schema", "sqlite_sequence", "sqlite_temp_master", "tables", "columns", "schemata",
             "views", "key_column_usage", "table_constraints", "routines", "parts", "data_skipping_indices", "processes",
             "query_log", "mutations", "merges", "replicas", "settings", "databases", "dictionaries", "part_log", "disks",
             "clusters", "functions", "one", "numbers", "dual", "parts_columns", "projection_parts", "detached_parts"}
STARTS = {"workflow", "child_workflow", "task"}     # an activity runs in the worker of its workflow
HOST = re.compile(r"[\w\-]+(\.[\w\-]+)+(:\d+)?")


def _repo(tid: str) -> str:
    return tid.split(":", 1)[-1].split("/", 1)[0]


def _catalogue(s: dict) -> bool:
    undefined = not s.get("at") or "definition" in (s.get("unknown") or [])
    return undefined and (s["name"].lower() in CATALOGUE or s["name"].lower().startswith("pg_"))


def ends(m: Map) -> dict:
    """{key: loose end}: kind, name, depends (entry ids), at, calls."""
    by_store: dict[str, dict[str, list]] = defaultdict(lambda: {"w": [], "r": []})
    for l in m.links:
        if l["type"] in ("writes", "reads") and l["to"] in m.things and m.things[l["to"]]["type"] == "store":
            if l["type"] == "writes" and str(l.get("how") or "").lower() in NOT_A_FILL:
                continue
            by_store[l["to"]]["w" if l["type"] == "writes" else "r"].append(l)
    names: dict[str, list[dict]] = defaultdict(list)
    for s in m.of_type("store"):
        if s["kind"] not in ("queue", "file") and not _catalogue(s) and not s.get("query_time"):     # a data file is its own source
            names[s.get("store_group") or s["name"].lower()].append(s)     # read as different engines: apart (join.py)
    out: dict[str, dict] = {}
    for name, ss in names.items():
        ids = {s["id"] for s in ss}
        w = [l for i in ids for l in by_store[i]["w"]]
        r = [l for i in ids for l in by_store[i]["r"]]
        we = [l for l in w if l["from"].startswith("entry:")]
        re_ = [l for l in r if l["from"].startswith("entry:")]
        proven = all(set(s.get("same_as") or []) | {s["id"]} >= ids for s in ss)
        apart = len({_repo(l["from"]) for l in we} | {_repo(l["from"]) for l in re_}) > 1 and not proven
        key = "store:" + name
        if re_ and not w:
            out[key + ":unwritten"] = {"kind": "read, never written", "name": ss[0]["name"], "depends": sorted({l["from"] for l in re_}),
                                       "at": sorted(l["at"] for l in re_)[0]}
        elif re_ and not we:        # the writer is found, but nothing ties it to an entry point (a script, a loop)
            out[key + ":unrun"] = {"kind": "written only by code no entry point runs", "name": ss[0]["name"],
                                   "depends": sorted({l["from"] for l in re_}), "at": sorted(l["at"] for l in w)[0]}
        elif we and not r:
            out[key + ":unread"] = {"kind": "written, never read", "name": ss[0]["name"], "depends": sorted({l["from"] for l in we}),
                                    "at": sorted(l["at"] for l in we)[0]}
        if apart and we and re_:
            out[key + ":same_name"] = {"kind": "same name, not proven one store", "name": ss[0]["name"],
                                       "depends": sorted({l["from"] for l in re_ + we}), "at": sorted(l["at"] for l in we)[0],
                                       "repos": sorted({_repo(s["id"]) for s in ss})}
    workers = {n.lower() for e in m.of_type("entry") if e["kind"] == "workflow" and e.get("registers", "workflow") == "workflow"
               for n in (e.get("names") or [e["name"], e["name"].split(".")[-1]])}
    for l in m.links:
        c = l.get("call") or {}
        if l["type"] != "calls" or c.get("kind") not in STARTS or not c.get("path"):
            continue
        if l.get("across_repos") or m.things.get(l["to"], {}).get("type") == "entry" or c["path"].lower() in workers:
            continue
        e = out.setdefault("start:" + c["path"].lower(), {"kind": "workflow started, no worker here", "name": c["path"],
                                                          "depends": [], "at": l["at"], "calls": 0})
        e["calls"] += 1
        if l["from"].startswith("entry:") and l["from"] not in e["depends"]:
            e["depends"].append(l["from"])
    asks = {q.get("at"): q for q in m.product.get("questions") or [] if q.get("kind") != "same_name"}
    for l in m.links:           # calls with one end here (join.py marks them)
        c = l.get("call") or {}
        if l["type"] != "calls" or not l.get("not_connected"):
            continue
        host = c.get("host_hint") or ""
        outside = bool(HOST.fullmatch(host)) and not host.lower().startswith(("localhost", "127.", "0.0.0.0"))
        key = "call:" + (host.lower() if host else f"{c.get('method', '')} {c.get('path') or l['at']}")
        e = out.setdefault(key, {"kind": "outside service" if outside else "other end not here",
                                 "name": host or f"{c.get('method', '')} {c.get('path') or '?'}".strip(),
                                 "ask": (asks.get(l["at"]) or {}).get("ask") or "", "at": l["at"], "depends": [], "calls": 0,
                                 "address": "" if outside or not host else "env" if re.fullmatch(r"[A-Z][A-Z0-9_]+", host) else "variable"})
        e["calls"] += 1
        if l["from"].startswith("entry:") and l["from"] not in e["depends"]:
            e["depends"].append(l["from"])
    for q in m.product.get("questions") or []:      # queues with one end here
        if str(q.get("ask", "")).startswith(("who consumes queue", "who sends to queue")):
            out["queue:" + q["ask"]] = {"kind": "other end not here", "name": q["ask"], "ask": q["ask"], "at": q.get("at") or "",
                                        "depends": [], "calls": q.get("calls", 1)}
    return out


def _family(name: str) -> str:
    w = re.split(r"[_\-.]", name.lower())
    return w[0] if len(w) > 1 and len(w[0]) >= 3 else ""


def questions(m: Map, loose: dict | None = None) -> list[dict]:
    """The loose ends as questions, most entry points first. `ask` is one line in the product's own names; `covers`
    names the loose ends it stands for. Outside services are counted, not asked."""
    loose = ends(m) if loose is None else loose
    fam: dict[str, list[str]] = defaultdict(list)
    for key, e in loose.items():
        if e["kind"] == "read, never written" and _family(e["name"]):
            fam[_family(e["name"])].append(key)
    grouped = {k for ks in fam.values() if len(ks) > 1 for k in ks}
    pages_of: dict[str, set[str]] = defaultdict(set)     # an endpoint -> the pages that call it
    for l in m.links:
        if l["type"] == "calls" and m.things.get(l["from"], {}).get("kind") == "page":
            pages_of[l["to"]].add(l["from"])

    def pages(dep) -> str:
        n = len({p for d in dep for p in pages_of.get(d, ())})
        return f" ({n} page{'s' if n != 1 else ''} call them)" if n else ""
    out = []
    for f, ks in fam.items():
        if len(ks) < 2:
            continue
        es = sorted((loose[k] for k in ks), key=lambda e: (-len(e["depends"]), e["name"]))
        dep = {d for e in es for d in e["depends"]}
        names = ", ".join(e["name"] for e in es[:3]) + (f" +{len(es) - 3}" if len(es) > 3 else "")
        out.append({"key": "stores:" + f, "kind": "read, never written", "entries": len(dep), "calls": 0, "at": es[0]["at"],
                    "covers": sorted(ks),
                    "ask": f"{len(dep)} entry points{pages(dep)} read {len(es)} {f}_* tables ({names}) and nothing connected writes them. "
                           f"Connect the repository that does?"})
    for key, e in loose.items():
        if key in grouped or e["kind"] == "outside service":
            continue
        n = len(e["depends"])
        s = "s" if n != 1 else ""
        if e["kind"] == "read, never written":
            ask = f"{n} entry point{s}{pages(e['depends'])} read {e['name']} and nothing connected writes it. Connect the repository that does?"
        elif e["kind"] == "written only by code no entry point runs":
            ask = f"{n} entry point{s} read {e['name']}; its only writer is this line, and no entry point is seen running it. What runs it?"
        elif e["kind"] == "written, never read":
            ask = f"{e['name']} is written by {n} entry point{s} and read by nothing connected. Who reads it?"
        elif e["kind"] == "same name, not proven one store":
            ask = f"{e['name']} is written and read in {', '.join(e['repos'])} ({n} entry points). One store?"
        elif e["kind"] == "workflow started, no worker here":
            ask = f"{n} entry point{s} start workflow {e['name']} and nothing connected runs it. Connect the worker's repository?"
        elif e.get("address") == "env":
            ask = f"{n} entry point{s} call the service at {e['name']} ({e['calls']} calls). Connect the repository that serves it?"
        elif e.get("address") == "variable":
            ask = f"{e['calls']} calls take their address from `{e['name']}`, set at run time. Which service is it?"
        elif n and not e.get("address"):
            ask = f"{n} entry point{s} call {e['name']} and no connected repository serves it. Where is it served?"
        else:
            ask = e.get("ask") or f"where does {e['name']} go?"
        out.append({"key": key, "kind": e["kind"], "ask": ask, "at": e["at"], "entries": n, "calls": e.get("calls", 0),
                    "covers": [key]})
    return sorted(out, key=lambda q: (-q["entries"], -q["calls"], q["key"]))


def add(m: Map, qs: list[dict]) -> None:
    """More questions into the map's list (define.py: which place is the definition), ranked with the rest."""
    if qs:
        got = [q for q in m.product.get("loose_ends") or [] if q.get("key") not in {x["key"] for x in qs}] + qs
        m.product["loose_ends"] = sorted(got, key=lambda q: (-q["entries"], -q.get("calls", 0), q["key"]))


def counts(loose: dict) -> dict:
    c: dict[str, int] = defaultdict(int)
    for e in loose.values():
        c[e["kind"]] += 1
    return dict(c)


def apply(m: Map) -> dict:
    loose = ends(m)
    m.product["loose_ends"] = questions(m, loose)
    m.product["loose_end_keys"] = sorted(loose)
    return counts(loose)
