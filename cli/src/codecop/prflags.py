"""New-code problems a pull-request comment leads with: high-precision flags that need no sandbox win.

On the lines a pull request adds or changes (its diff hunks; without a diff, the findings `ci compare` calls new), from the
head scan's own stage files, never from the agent's opinion:

  unindexed      a query whose filter or join columns on a table have no index or key behind them (access[].filters all
                 `key: none`, so no other filter narrows the read through an index), on a table that is or will be large:
                 its plausible size (real catalog, a person's note, the profile's estimate) or the size from which its
                 saving matters (mattersfrom.py) at `[ci] large_table_rows` or more
  loop           a loop that runs a statement per item (patterns.json), its loop line in the diff
  no_timeout     a call without a timeout (calls kind `no_timeout`), a database client with no statement timeout or
                 max_execution_time (dbconn)
  per_request    a client, pool or connection built per request or per call (calls `client_per_call`, setup kind, dbconn
                 `connection_per_task`)

A finding the scan measured as nothing to gain (already shared, runs once, a library default) is left out, and so is a
verified win: the comment lists those apart. Every row is worded as a flag with its evidence, never as a win or a fix.
"""

from __future__ import annotations

import json
from pathlib import Path

LARGE_ROWS = 100_000
WORDS = {"unindexed": "No index behind the filter", "loop": "Statement per item of a loop", "no_timeout": "No timeout",
         "per_request": "Client built per request"}


def _in_hunks(file: str, line: int, hunks: dict | None) -> bool:
    if hunks is None:
        return True
    for f, ranges in hunks.items():
        if f == file or file.endswith("/" + f) or f.endswith("/" + file):
            return any(a <= line <= b for a, b in ranges)
    return False


def _unindexed(f: dict, large: int) -> dict | None:
    mf = ((f.get("outcome") or {}).get("evidence") or {}).get("matters_from") or {}
    mf = mf if isinstance(mf, dict) else {}
    for a in f.get("access") or []:
        filters = [x for x in a.get("filters") or [] if isinstance(x, dict) and x.get("column")]
        if not filters or any(x.get("key") not in ("none", "skipped", None) for x in filters):
            continue        # another filter on the table reads through an index: the read is narrowed already
        rows = int(a.get("rows_estimate") or 0)
        basis = a.get("rows_label") or ""
        est = int(mf.get("rows") or 0) if mf.get("table") == str(a.get("table")).split(".")[-1].lower() else 0
        if rows < large and not (est and est <= max(rows, 1) * 10 and est >= large):
            continue
        cols = ", ".join(dict.fromkeys(str(x["column"]) + (f" ({x['op']})" if x.get("op") not in (None, "eq") else "") for x in filters))
        have = [i.get("name") for i in a.get("indexes") or [] if i.get("state") != "used" and not i.get("primary")
                and {str(c).replace('"', "") for c in i.get("columns") or []} & {str(x["column"]) for x in filters}]
        size = f"about {rows:,} rows" + (f" ({basis.split('(', 1)[-1].rstrip(')')})" if "(" in basis else "")
        key = f"; the key is ({', '.join(a['order_by'])})" if a.get("order_by") else ""
        why = (f"index {', '.join(have[:2])} exists and cannot serve this filter" if have else "no index or key serves it") + key
        return {"what": "unindexed", "evidence": f"{cols} on {a.get('table')}: {why}; {size}"
                + (f"; {mf['words']}" if mf.get("words") else "")}
    return None


def of_finding(f: dict, large: int) -> dict | None:
    o = f.get("outcome") or {}
    kind, sc = f.get("kind") or "query", str(f.get("scenario") or "")
    if o.get("state") == "fixed":
        return None         # a verified fix: listed apart, with the sandbox's numbers
    if kind == "query":
        # the code's access analysis decides, not the sandbox: generated data can make a filter match every row ("cheap")
        return _unindexed(f, large)
    if o.get("state") == "nothing_to_gain":
        return None         # measured or cited as fine: already shared, runs once, a library default
    if (kind == "calls" and sc == "no_timeout") or (kind == "dbconn" and sc in ("no_statement_timeout", "no_max_execution_time")):
        return {"what": "no_timeout", "evidence": f.get("summary") or f.get("title") or sc}
    if (kind == "calls" and sc == "client_per_call") or kind == "setup" or (kind == "dbconn" and sc == "connection_per_task"):
        return {"what": "per_request", "evidence": f.get("summary") or f.get("title") or sc}
    return None


def collect(runs: list[dict], hunks: dict | None, new_ids: set | None = None, settings: dict | None = None) -> list[dict]:
    """[{what, finding, engine, file, line, title, evidence}] over the head runs (cicmd.head_runs), first by kind of problem.
    `hunks` None: no diff to read, so only findings in `new_ids` (compare's new) count."""
    large = int((settings or {}).get("large_table_rows") or LARGE_ROWS)
    rows: list[dict] = []
    seen = set()
    for r in runs:
        for f in (r.get("findings") or {}).get("findings") or []:
            site = f.get("site") or {}
            file, line = str(site.get("file") or ""), int(site.get("line") or 0)
            if hunks is not None and not _in_hunks(file, line, hunks):
                continue
            if hunks is None and f.get("id") not in (new_ids or set()):
                continue
            got = of_finding(f, large)
            key = (got or {}).get("what"), file, line
            if got and key not in seen:
                seen.add(key)
                rows.append({**got, "finding": f.get("finding") or f.get("id"), "engine": r.get("engine") or "", "file": file, "line": line,
                             "title": f.get("title") or ""})
        rows += _loops(Path(r["dir"]) if r.get("dir") else None, hunks, r.get("engine") or "", seen)
    order = list(WORDS)
    return sorted(rows, key=lambda x: (order.index(x["what"]), x["file"], x["line"]))


def _loops(out_dir: Path | None, hunks: dict | None, engine: str, seen: set) -> list[dict]:
    if out_dir is None or hunks is None:
        return []
    try:
        pats = json.loads((out_dir / "patterns.json").read_text()).get("patterns") or []
    except (OSError, ValueError):
        return []
    out = []
    for p in pats:
        loop = (p.get("loops") or [{}])[0]
        file, line = str(loop.get("file") or ""), int(loop.get("line") or 0)
        if not file or not _in_hunks(file, line, hunks) or ("loop", file, line) in seen:
            continue
        seen.add(("loop", file, line))
        n = len(p.get("members") or p.get("statements") or []) or 1
        out.append({"what": "loop", "finding": p.get("id"), "engine": engine, "file": file, "line": line,
                    "title": str(p.get("kind") or "loop").replace("_", " "),
                    "evidence": f"{n} statement{'s' if n != 1 else ''} run once per item of the loop in {loop.get('function') or 'this function'}"
                                + (" (code verified)" if loop.get("verified") else "")})
    return out


def lines(rows: list[dict], several: bool, cell, where, max_rows: int) -> list[str]:
    """The comment's first table: flagged, not sandbox-verified."""
    if not rows:
        return []
    out = ["", f"#### New-code problems · {len(rows)} flagged", "",
           "Read from the code and the scan's own analysis, not from a sandbox win: each is a flag with its evidence.", "",
           "| Problem | Where | Finding | Evidence |", "|---|---|---|---|"]
    for x in rows[:max_rows]:
        label = str(x["finding"] or "") + (f" ({x['engine']})" if several and x["engine"] else "")
        out.append(f"| {WORDS[x['what']]} | {where(x)} | {cell(label)} {cell(x['title'][:80])} | {cell(x['evidence'][:220])} |")
    if len(rows) > max_rows:
        out.append(f"\nand {len(rows) - max_rows} more.")
    return out
