"""Workflow starts joined to the workers that run them, within and across repositories (parsed, no model).

A worker's workflow entry point carries the names it is registered under (`names`): the `Name` option of the
registration (a constant resolved like the start's name, discover/workflow_starts.py), else the function or class name
without its package (Temporal's default: Go registers `pkg.Fn` as `Fn`; Python a class's name or `@workflow.defn(name=)`).
Whether it registers a workflow or an activity is read from the registration line (`RegisterActivity`, `@activity.defn`).
A start (`calls` with `call.kind` workflow) whose name one of them registers becomes a link to that entry point; across
repositories it is marked `across_repos` and counted under `workflow`. A start nothing connected registers stays a
call to the outside (loose.py asks about it).
"""

from __future__ import annotations

import re
from pathlib import Path

from ..discover import workflow_starts as ws
from ..discover.base import read_text
from .model import Map

NAME_OPT = re.compile(r"""\bName\s*:\s*([A-Za-z_][\w.]*|"[^"\n]*")""")
PY_NAME = re.compile(r"""@(?:workflow|activity)\.defn\(\s*name\s*=\s*([A-Za-z_][\w.]*|["'][^"'\n]*["'])""")


def _repo(tid: str) -> str:
    return tid.split(":", 1)[-1].split("/", 1)[0]


def _file_line(where: str) -> tuple[str, int] | None:
    m = re.match(r"^(?:[^:]+:)?(.+?):(\d+)", where or "")
    return (m.group(1), int(m.group(2))) if m else None


def _index(root: Path) -> dict:
    by_lang: dict[str, list[str]] = {}
    ext = {".rs": "rust", ".go": "go", ".py": "python", ".ts": "typescript", ".tsx": "typescript", ".js": "typescript"}
    texts = {}
    for p in root.rglob("*"):
        lang = ext.get(p.suffix)
        if not lang or "node_modules" in p.parts or not p.is_file():
            continue
        rel = str(p.relative_to(root))
        src = read_text(p)
        if src and ("onst" in src or "=" in src):
            by_lang.setdefault(lang, []).append(rel)
            texts[rel] = src
    return ws.constants(root, by_lang, texts)


def names(m: Map, roots: dict[str, Path]) -> int:
    """Put `names` and `registers` on each workflow entry point; returns how many got a name from a constant."""
    idx: dict[str, dict] = {}
    got = 0
    for e in m.of_type("entry"):
        if e["kind"] != "workflow":
            continue
        repo = _repo(e["id"])
        root = roots.get(repo)
        fl = _file_line((e.get("trigger") or {}).get("at") or e.get("at") or "")
        own = {e["name"], e["name"].split(".")[-1], e["name"].split(".")[0]}
        kind = "workflow"
        if root and fl:
            lines = (read_text(root / fl[0]) or "").splitlines()
            at_line = lines[fl[1] - 1] if 0 < fl[1] <= len(lines) else ""
            near = "\n".join(lines[max(0, fl[1] - 6):fl[1]])
            if re.search(r"RegisterActivity|@activity\.defn|activity\.defn", at_line + "\n" + near if "Register" not in at_line else at_line):
                kind = "activity"
            opt = NAME_OPT.search(at_line) or PY_NAME.search(near)
            if opt:
                if repo not in idx:
                    idx[repo] = _index(root)
                v = ws.resolve(opt.group(1), fl[0], idx[repo])
                if v:
                    own.add(v)
                    got += 1
        e["registers"] = kind
        e["names"] = sorted(n for n in own if n)
    return got


def join(m: Map, roots: dict[str, Path]) -> dict:
    """Starts linked to the workflow entry points that register their name. Counts by where the worker is."""
    names(m, roots)
    by_name: dict[str, list[dict]] = {}
    for e in m.of_type("entry"):
        if e["kind"] == "workflow" and e.get("registers") == "workflow":
            for n in e.get("names") or []:
                by_name.setdefault(n, []).append(e)
    counts = {"workflow": 0, "workflow_same_repo": 0, "workflow_no_worker": 0}
    keep, new = [], []
    for l in m.links:
        c = l.get("call") or {}
        if l["type"] != "calls" or c.get("kind") != "workflow" or not c.get("path"):
            keep.append(l)
            continue
        targets = by_name.get(c["path"]) or []
        if not targets:
            counts["workflow_no_worker"] += 1
            keep.append(l)
            continue
        me = _repo(l["from"])
        other = [e for e in targets if _repo(e["id"]) != me]
        same = [e for e in targets if _repo(e["id"]) == me]
        for e in same or other:     # a worker in its own repository wins
            across = _repo(e["id"]) != me
            new.append({**{k: v for k, v in l.items() if k != "to"}, "to": e["id"], "op": f"start workflow {c['path']}",
                        "match": "workflow type name" + (f" registered at {e.get('at')}" if e.get("at") else ""),
                        **({"across_repos": True} if across else {})})
            counts["workflow" if across else "workflow_same_repo"] += 1
    m.links = keep
    m._link_keys = {(l["type"], l["from"], l["to"], l.get("at")) for l in m.links}
    for l in new:
        m.link(l)
    for e in m.of_type("entry"):        # the entry's effects follow its links
        calls = list(dict.fromkeys(l["to"] for l in m.links if l["from"] == e["id"] and l["type"] == "calls"))
        e["effects"] = [x for x in e.get("effects") or [] if not x.get("calls")] + [{"calls": c} for c in calls]
    used = {l["to"] for l in m.links}
    for tid in [t["id"] for t in m.of_type("external") if t["id"] not in used]:
        del m.things[tid]
    m.product.setdefault("join", {}).update({k: v for k, v in counts.items() if v})
    return counts
