"""Calls across repositories whose route parsing could not establish (the URL is a link another service returned, or
is built at run time): a model reads them, only these, and each answer is checked (Sonnet; `arch build --ask-links`).

The model sees the call's lines, what parsing found (which repository, from which response), the routes that
repository serves and its lines that build links. It picks one listed route or says unknown. Kept only when the route
is listed, its method fits the call, and the target line it cites exists and holds a literal segment of the route; then
the link is `found: read` with the checks passed. Answers are kept by the text asked, so a rebuild asks nothing again.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .. import budget, verdicts
from ..agent import AgentError
from .join import repo_of, split_route, template, tidy
from .model import Map

STEP = "arch_link"
VERSION = "1"
budget.register_queue_kind("arch_link", step=STEP, label="calls across repositories with a run-time URL",
                           next_step="arch_build_agent", items_per_call=20, cost=(0.01, 0.03), small=True)
PROMPT = """You match HTTP calls between services. Each item is one call in a caller repository whose URL is built at run
time (a link another service returned, or a request field). Parsing already found which repository serves it. Using
only the lines given, say which ONE of that repository's listed routes the call requests, or "unknown" when the lines
do not settle it. `evidence` is the path:line (from the target lines given) that shows the path the URL has. Do not guess.
"""
SCHEMA = {"type": "object", "properties": {"answers": {"type": "array", "items": {"type": "object", "properties": {
    "id": {"type": "string"}, "route": {"type": "string"}, "evidence": {"type": "string"}}, "required": ["id", "route"]}}},
    "required": ["answers"]}
LINK_WORDS = re.compile(r"href|_links|\blinks?\b|Link\(|\bURL\b|url", re.I)


def _lines(root: Path, rel: str) -> list[str]:
    try:
        return (root / rel).read_text(errors="replace").splitlines()
    except OSError:
        return []


def _split_at(at: str) -> tuple[str, str, int]:
    repo, _, rest = at.partition(":")
    f, _, n = rest.rpartition(":")
    return repo, f, int(n.split("-")[0]) if n.split("-")[0].isdigit() else 0


def run(m: Map, roots: dict[str, Path], runner, answers: verdicts.Answers | None, log=print) -> dict:
    todo = [l for l in m.links if l.get("across_repos") and "route" in (l.get("unknown") or [])]
    stats = {"asked": 0, "kept": 0, "unknown": 0, "rejected": 0, "calls": 0, "cached": 0, "cost_usd": 0.0}
    if not todo:
        return stats
    items, by_id = [], {}
    for k, l in enumerate(todo):
        repo, f, n = _split_at(l["at"])
        target = repo_of(l["to"])
        src = _lines(roots[repo], f)
        call = "\n".join(f"{f}:{i + 1}: {src[i]}" for i in range(max(0, n - 12), min(len(src), n + 3)))
        routes = [e for e in m.of_type("entry") if repo_of(e["id"]) == target and e["kind"] == "endpoint"]
        hits = []
        for rel in sorted({e["at"].split(":", 1)[1].rpartition(":")[0] for e in routes} | _link_files(roots[target])):
            for i, text in enumerate(_lines(roots[target], rel)):
                if LINK_WORDS.search(text) and len(hits) < 60:
                    hits.append(f"{rel}:{i + 1}: {text.strip()[:160]}")
        item = {"id": f"c{k}", "call": call, "found_by_parsing": l.get("match", ""), "method": l.get("op", "").split(" ")[0],
                "target_repo": target, "routes": [e["name"] for e in routes], "target_lines": hits}
        items.append(item)
        by_id[item["id"]] = (l, routes, target)
    text = PROMPT + "\n" + json.dumps(items, ensure_ascii=False, indent=0)
    ck = answers.key(STEP, text, [], VERSION, "sonnet") if answers else ""
    got = answers.get(ck) if answers else None
    if got is not None:
        out = got.get("answer") or {}
        stats["cached"] += 1
    else:
        try:
            runner.tell(STEP, len(items))
        except AttributeError:
            pass
        try:
            res = runner.run(text, SCHEMA, next(iter(roots.values())), model="sonnet", max_budget_usd=1.0, timeout_s=600)
        except AgentError as exc:
            # This is the last step before saving the map. Leave the routes open for a retry.
            stats["unreviewed"] = len(items)
            log(f"Cross-repository routes left for review: {len(items)} ({str(exc)[:120]})")
            return stats
        out = res.output or {}
        stats["calls"] += 1
        stats["cost_usd"] += res.cost_usd
        if answers is not None:
            answers.put(ck, {"kind": STEP, "answer": out, "model": "sonnet", "at": verdicts.now()})
            answers.save()
    stats["asked"] = len(items)
    for a in out.get("answers") or []:
        if a.get("id") not in by_id:
            continue
        l, routes, target = by_id[a["id"]]
        route = (a.get("route") or "").strip()
        e = next((x for x in routes if x["name"] == route), None)
        if e is None:
            stats["unknown" if route.lower() == "unknown" else "rejected"] += 1
            continue
        meth = split_route(e["name"])[0]
        call_m = l.get("op", "").split(" ")[0] or "GET"
        ev = (a.get("evidence") or "").strip()
        ef, _, en = ev.rpartition(":")
        ef = ef.split(":", 1)[-1] if ef.startswith(target + ":") else ef
        src = _lines(roots[target], ef)
        n = int(en) if en.isdigit() and 0 < int(en) <= len(src) else 0
        lits = [s for s in template(split_route(e["name"])[1]) if s != "{}"]
        checks = []
        if meth in (call_m, "ANY"):
            checks.append("method")
        if n and any(s in src[n - 1].lower() for s in lits):
            checks.append("literal_on_line")
        elif n and any(s in x.lower() for x in src[max(0, n - 26):n + 5] for s in lits):
            checks.append("literal_near_line")      # the line builds the URL from a table or constant just above it
        if len(checks) < 2:
            stats["rejected"] += 1
            continue
        l.update(to=e["id"], op=e["name"], found="read", check=["route_listed"] + checks, evidence=f"{target}:{ef}:{en}")
        l.pop("unknown", None)
        stats["kept"] += 1
    m._link_keys = {(x["type"], x["from"], x["to"], x.get("at")) for x in m.links}
    tidy(m)
    from .join import handoffs
    handoffs(m)
    log(f"links read: {stats['asked']} asked, {stats['kept']} kept, {stats['unknown']} unknown, {stats['rejected']} rejected; "
        f"{stats['calls']} calls, ${stats['cost_usd']:.2f} (estimate)")
    return stats


def _link_files(root: Path) -> set[str]:
    """Files of the target that name links (a `links` file or package): where response links are built."""
    out = set()
    for p in root.rglob("*"):
        if p.is_file() and re.search(r"link", p.name, re.I) and p.suffix in (".go", ".java", ".js", ".ts", ".py", ".kt") \
                and "test" not in p.name.lower() and "/vendor/" not in str(p) and "node_modules" not in str(p):
            out.add(str(p.relative_to(root)))
    return out
