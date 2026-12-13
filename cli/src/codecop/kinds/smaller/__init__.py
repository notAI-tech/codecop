"""The smaller kind ("Could be smaller"): the few places where a repository could lose code, read from its call graph.

A full scan writes the call graph (callgraph.py) to `<out>/callgraph.json` and ranks four finders over it (finders.py):
two files that are copies of each other, near-duplicate functions (test helpers included), unused exports and functions
(after guards for code a framework or the language calls, names looked up at run time, library interfaces, bundles,
the public API of a published package, entry points and tests), and long files or functions that are edited often (at
most 3 a list). At most 15 items; an item under the confidence floor is not listed, so an empty list is a normal result.

These are hints, read from the code and not tested: the kind files no finding, so nothing here fails a check or is
counted with the slow or wrong findings. The list rides in findings.json under `kinds.smaller.items` (and the full
document in `<out>/smaller.json`); each item carries the task to hand a coding agent, whose check is that the
repository's tests still pass. A scan of a change (`--changed-since`) lists nothing here: a change gets its two hints
from `what_to_prove` instead (change.py). No model is asked.

Settings, `[kinds.smaller]` in codecop.toml: `enabled` (true), `max_items` (15), `floor` (40: the score under which an
item is not listed).
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from .. import Kind, register, site_id

FILE = "smaller.json"
SCHEMA_VERSION = 1
TITLE = "Could be smaller"
EMPTY = "Nothing here clears the bar"
READ = "read from code, not tested"
CHANGE = "a scan of a change lists nothing here"


LEAVE = {"unused": "If something does use it in a way the call graph cannot see (a name built at run time, a plugin, a "
                   "public API), leave it and say why.",
         "copy": "If the copies must stay apart (separate deployables, a copy kept on purpose), leave them and say why.",
         "duplicate": "If the copies must stay apart (separate deployables, a copy kept on purpose), leave them and say why.",
         "split": "Move code; do not rewrite it."}


def task(it: dict) -> str:
    """The item as a small task for a coding agent: the files, the action, the lines expected to go, the check."""
    files = list(dict.fromkeys(m["file"] for m in it.get("members") or []))
    where = "; ".join(f"{m['file']}:{m['line']}" + (f"-{m['end']}" if m.get("end") and m["end"] != m["line"] else "")
                      + (f" `{m['name']}`" if m.get("name") else "") for m in (it.get("members") or [])[:8])
    more = f" (and {it['more_members']} more like it)" if it.get("more_members") else ""
    lines = [f"{TITLE} {it.get('id', '')} ({it['what'].lower()}): {it['do']}.",
             f"Where: {where}{more}.",
             f"Files: {', '.join(files[:8])}." if len(files) > 1 else "",
             (f"Expect about {it['lines']} lines to go." if it.get("lines") else "Expect few lines to go: this moves code into smaller files or functions."),
             "Keep behaviour exactly as it is. " + LEAVE.get(it.get("kind") or "", ""),
             "Check: run the repository's tests; they must still pass.",
             ("Larger task: a split takes several steps; stop at a point where the tests pass." if it.get("size") == "larger"
              else "Small task: a deletion or a merge.")]
    return "\n".join(x.strip() for x in lines if x.strip())


def _change_scan() -> bool:
    from ... import changed
    return bool((changed.ACTIVE or {}).get("ref"))


def load(out_dir: Path) -> dict | None:
    try:
        doc = json.loads((Path(out_dir) / FILE).read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def build(root: Path, out_dir: Path, settings: dict | None = None, log=None) -> dict:
    """Build the graph, write callgraph.json and smaller.json in `out_dir`, return the smaller document."""
    from ... import callgraph
    from . import finders
    st = settings or {}
    t0 = time.monotonic()
    g = callgraph.build(Path(root), progress=log)
    path = callgraph.write(g, out_dir)
    got = finders.find(g, max_items=int(st.get("max_items") or finders.MAX_ITEMS), floor=float(st.get("floor") or finders.FLOOR))
    items = got["items"]
    for i, it in enumerate(items, 1):
        it["id"] = f"CS-{i}"
        it["task"] = task(it)
    doc = {"schema_version": SCHEMA_VERSION, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "items": items,
           "candidates": got["candidates"], "sizes": got["sizes"], "floor": float(st.get("floor") or finders.FLOOR),
           "graph": {"functions": len(g.fns), "files": len(g.files), "bytes": path.stat().st_size, "seconds": g.doc["seconds"],
                     "not_parsed": g.doc["not_parsed"], "set_aside": g.doc["set_aside"], "truncated": g.doc["truncated"],
                     "commit": g.doc["commit"]},
           "removable": sum(it["lines"] for it in items), "seconds": round(time.monotonic() - t0, 1)}
    (Path(out_dir) / FILE).write_text(json.dumps(doc, ensure_ascii=False, indent=1))
    return doc


def find_doc(out_dir: Path | None) -> dict | None:
    """The last full scan's list: <out>/smaller.json, else one in an engine's folder of a multi-engine scan."""
    if out_dir is None:
        return None
    out_dir = Path(out_dir)
    for p in [out_dir] + (sorted(x for x in out_dir.iterdir() if x.is_dir()) if out_dir.is_dir() else []):
        doc = load(p)
        if doc is not None and isinstance(doc.get("items"), list):
            return doc
    return None


def item_line(it: dict) -> str:
    return (f"{it['id']} [{it['what']}] {it['where']}: {it['do']}; about {it['lines']} lines" if it.get("lines") else
            f"{it['id']} [{it['what']}] {it['where']}: {it['do']}") + f"; edited {it['edits']} times in 180 days" \
        + (" (larger task)" if it.get("size") == "larger" else "")


def agent_text(out_dir: Path | None, limit: int = 15) -> str:
    """The list for the MCP `scan` tool: one line per item, then each item's task to hand a coding agent."""
    doc = find_doc(out_dir)
    if doc is None:
        return "Not read yet: the last local scan did not list it (an older CLI, or `--skip smaller`)."
    items = doc["items"][:max(1, limit)]
    if not items:
        return f"{EMPTY} (the four finders read the whole repository; an empty list is a normal result)."
    out = [f"{len(doc['items'])} item{'s' if len(doc['items']) != 1 else ''}, {READ}; never counted as findings, never "
           "failing a check. Hand one to a coding agent as a small task: its tests must still pass."]
    out += [f"- {item_line(it)}" for it in items]
    out += ["", "Tasks (one per item, to hand over as it is):"]
    for it in items:
        out += ["", it.get("task") or task(it)]
    return "\n".join(out)


def not_parsed_line(doc: dict | None) -> str:
    np = ((doc or {}).get("graph") or {}).get("not_parsed") or {}
    return ("not parsed: " + ", ".join(f"{n} {ext} file{'s' if n != 1 else ''}" for ext, n in sorted(np.items()))) if np else ""


@register
class Smaller(Kind):
    name = "smaller"
    label = TITLE
    one = "place the code could be smaller"
    prefix = "CS"
    unit = "item"
    scoped_sites = True
    items_per_call = 1
    cost_per_item_usd = (0.0, 0.0)
    lists_only = True       # files no finding: its list rides in findings.json `kinds.smaller.items` (pipeline.merge)
    reasons = {}

    def rules(self, ctx, sites):
        if _change_scan():      # a change gets its hints from what_to_prove (change.py), not a repository list
            (Path(ctx.out_dir) / FILE).write_text(json.dumps({"schema_version": SCHEMA_VERSION, "skipped": CHANGE}))
            return []
        doc = build(ctx.root, ctx.out_dir, ctx.settings, ctx.say)
        return [{**it, "id": site_id(self.name, it["file"], it.get("name") or it["sub"], it["key"]), "item": it["id"], "ask": False}
                for it in doc["items"]]

    def verify(self, ctx, cands):
        return []

    def coverage(self, ctx, sites):
        line = not_parsed_line(load(ctx.out_dir))
        return {"line": line} if line else None

    def section(self, out_dir: Path, doc: dict) -> dict:
        """What pipeline.merge adds to findings.json `kinds.smaller`: the list, and what it was read from."""
        full = load(out_dir) or {}
        if full.get("skipped"):
            return {"skipped": full["skipped"]}
        items = [{k: v for k, v in c.items() if k not in ("ask", "item")} | {"id": c.get("item") or c.get("id")}
                 for c in doc.get("candidates") or []]
        return {"items": items, "removable": sum(int(it.get("lines") or 0) for it in items),
                "graph": full.get("graph") or {}, "candidates": full.get("candidates") or {}}

    def report_html(self, ctx, findings):
        from ...report import e
        doc = load(ctx.out_dir)
        if doc is None or doc.get("skipped"):
            return ""
        items = doc.get("items") or []
        head = f"<h2>{e(TITLE)}</h2><p class=muted>{len(items)} item{'s' if len(items) != 1 else ''}, {READ}; never counted as findings" \
               + (f"; {e(not_parsed_line(doc))}" if not_parsed_line(doc) else "") + "</p>"
        if not items:
            return head + f"<p>{e(EMPTY)}.</p>"
        rows = "".join(f"<tr><td>{e(it['id'])}</td><td>{e(it['where'])}</td><td>{e(it['what'])}</td><td>{e(it['do'])}</td>"
                       f"<td>{it['lines']}</td><td>{it['edits']}</td><td><pre>{e(it.get('task') or '')}</pre></td></tr>" for it in items)
        return head + ("<table><tr><th>item</th><th>where</th><th>what</th><th>do</th><th>lines it removes</th><th>edits in 180 days</th>"
                       f"<th>task for an agent</th></tr>{rows}</table>")
