"""The hunts' reading plan: every entry point's own handler read once before any area is read twice.

With a limited budget a hunt reads a fifth to a third of the server files and often goes deep on a few. The plan lists,
ranked by what discovery knows (writes first, then money-like names and tables, then entry points with statements), the
files a hunt must open so that every entry point counts as read (coverage_checked: the file that sends its statements, or
its own file when it sends none). One file can serve many entry points (a shared service or repository module): the plan
picks, for each entry point in rank order, the file of its own that serves the most entry points not served yet.

The passes run one after another (database hunt, general hunt, checklist): each gets the plan less the files the passes
before it opened, so the scan as a whole spreads before it goes deep. `codecop scan --top-up` asks the database hunt again
with only the files no pass opened (`rest`). Whole-repository hunts only: a pull request's scope (huntscope) lists its own
places. Settings: `[hunt] plan_files` (rows shown in a prompt; 0: no plan).
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

MONEY = re.compile(r"pay|charg|invoice|refund|balance|wallet|order|checkout|cart|transfer|payout|credit|debit|billing|"
                   r"subscri|price|stock|inventor|ledger|coupon|discount|fund|withdraw|deposit|purchase|transaction|booking|"
                   r"reserv|seat|quota|points|reward", re.I)
PASS_FILES = {"hunt": "hunt.json", "general": "hunt_general.json", "checklist": "hunt_checklist.json"}


def _key(o: dict) -> tuple:
    return (o.get("kind"), o.get("name"), o.get("file"), o.get("line"))


def entries(inventory: dict) -> list[dict]:
    """Every non-test entry point with the files that send its statements, ranked best first."""
    listed = [e for e in inventory.get("entry_points") or [] if e.get("kind") != "test"]
    files: dict[tuple, set] = {}
    writes: dict[tuple, bool] = {}
    tables: dict[tuple, set] = {}
    count: dict[tuple, int] = {}
    for s in inventory.get("call_sites") or []:
        if s.get("is_test") or s.get("role") == "test" or not s.get("id") or not s.get("file"):
            continue
        for o in s.get("origins") or []:
            k = _key(o)
            files.setdefault(k, set()).add(s["file"])
            writes[k] = writes.get(k, False) or bool(s.get("writes"))
            tables.setdefault(k, set()).update(str(t) for t in s.get("tables") or [])
            count[k] = count.get(k, 0) + 1
    out = []
    for e in listed:
        k = _key(e)
        n = count.get(k, 0)
        money = bool(MONEY.search(" ".join([str(e.get("name") or ""), str(e.get("symbol") or ""), *sorted(tables.get(k) or ())])))
        score = 1.0 + 3.0 * bool(writes.get(k)) + 2.0 * money + (1.0 + min(n, 10) / 10 if n else 0.0)
        out.append({"key": k, "name": str(e.get("name") or ""), "kind": e.get("kind") or "", "file": e.get("file") or "",
                    "line": e.get("line"), "files": sorted(files.get(k) or {e.get("file") or ""} - {""}), "writes": bool(writes.get(k)),
                    "money": money, "statements": n, "score": round(score, 2)})
    out.sort(key=lambda x: (-x["score"], x["file"], str(x["line"])))
    return out


def plan(inventory: dict, keep: set | None = None, ranked: list[dict] | None = None) -> list[dict]:
    """[{file, entry_points: [names], writes, money, statements, score}] in reading order: each entry point in rank order
    is served by the file of its own that serves the most (by rank) entry points not served yet. `keep`: only these
    entry points (their keys: a scan limited to areas, sizeplan.py)."""
    eps = [e for e in (entries(inventory) if ranked is None else ranked) if e["files"] and (keep is None or e["key"] in keep)]
    by_file: dict[str, list[int]] = {}
    for i, e in enumerate(eps):
        for f in e["files"]:
            by_file.setdefault(f, []).append(i)
    served = [False] * len(eps)
    rows = []
    for i, e in enumerate(eps):
        if served[i]:
            continue
        best = max(e["files"], key=lambda f: (sum(eps[j]["score"] for j in by_file[f] if not served[j]), f.count("/") * -1, f))
        mine = [j for j in by_file[best] if not served[j]]
        for j in mine:
            served[j] = True
        got = [eps[j] for j in mine]
        rows.append({"file": best, "entry_points": [g["name"] for g in got], "keys": [g["key"] for g in got],
                     "writes": any(g["writes"] for g in got), "money": any(g["money"] for g in got),
                     "statements": sum(g["statements"] for g in got), "score": round(sum(g["score"] for g in got), 2)})
    return rows


def _inventory(out_dir: Path) -> dict:
    """The inventory, with the entry points the census found and discovery did not (census.plan_entries)."""
    from . import census
    return census.plan_entries(_load(Path(out_dir) / "inventory.json") or {}, census.load(out_dir))


def _load(path: Path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def pass_reads(out_dir: Path, commit: str | None = None) -> dict[str, set[str]]:
    """pass -> the files it opened (recorded reads; the database hunt's deps.files), for the passes stored for `commit`
    (every stored pass when None)."""
    out = {}
    for p, name in PASS_FILES.items():
        doc = _load(Path(out_dir) / name)
        if not isinstance(doc, dict) or doc.get("source") != "agent" or (commit is not None and doc.get("commit") != commit):
            continue
        if p == "hunt":
            deps = doc.get("deps") or {}
            got = set(deps.get("files") or []) if deps.get("reads_known") else set()
        else:
            got = set(doc.get("read_files") or [])
        out[p] = got
    return out


def for_pass(out_dir: Path, pass_: str, cap: int, rest: bool = False, also_read=(), files=None) -> tuple[str, dict]:
    """(the prompt's reading-plan section, its meta for the pass's stored doc) or ('', {}) with no plan: a pull
    request's scope, no entry point, or `cap` ([hunt] plan_files) 0. The plan less what the passes before this one opened
    (`rest`: less what every stored pass opened, a top-up's continuation) and `also_read` (this pass's earlier calls).
    `files`: a reading pass after the planned ones (readmore.py): these server files, in this order, as a continuation."""
    from . import hunt, huntscope
    if files is not None:
        return _more_section(out_dir, [f for f in files if f not in set(also_read)])
    cap = int(cap or 0)
    if cap <= 0 or huntscope.load(out_dir) is not None:
        return "", {}
    inv = _inventory(out_dir)
    rows = plan(inv, _area_keys(out_dir))
    if not rows:
        return "", {}
    commit = hunt.commit_of(out_dir)
    reads = pass_reads(out_dir, commit)
    before = list(PASS_FILES)[:list(PASS_FILES).index(pass_)] if not rest else list(PASS_FILES)
    done = set().union(*(reads.get(p) or set() for p in before)) if before else set()
    done |= set(also_read)
    from . import ledger    # read by an earlier scan, unchanged since (ledger.py): carried, not read again
    carried = ledger.read_files(out_dir) - done
    done |= carried
    changed = ledger.changed_files(out_dir)
    todo = sorted((r for r in rows if r["file"] not in done), key=lambda r: r["file"] not in changed)    # changed files first
    if not todo and carried:
        # every plan file is carried: the pass reads the server files no scan read yet, changed ones first (readmore)
        from . import readmore
        root = (_inventory(out_dir).get("repo") or {}).get("root")
        t = readmore.todo(Path(root), out_dir) if root and Path(root).is_dir() else None
        files = [f for f in (t or {}).get("files") or [] if f not in done]
        if files:
            return _more_section(out_dir, files[:max(cap, 1)])
    if not todo:
        return "", {"files": len(rows), "listed": 0, "left_out": len(rows), "rest": rest}
    eps = sum(len(r["entry_points"]) for r in rows)
    lines = []
    for r in todo[:cap]:
        names = r["entry_points"][:3]
        more = len(r["entry_points"]) - len(names)
        tags = [t for t, on in (("writes", r["writes"]), ("money", r["money"])) if on]
        lines.append(f"- `{r['file']}` · " + ", ".join(n[:80] for n in names) + (f" +{more}" if more else "")
                     + (" · " + " · ".join(tags) if tags else ""))
    head = ("\n\n## Reading plan: every entry point once before any area twice\n"
            f"Discovery found {eps} entry points. Each file below sends the statements of the entry points named after it (or is "
            "their handler when they send none), ranked: writes and money paths first. Open every file of this list, in this "
            "order, at least once before you read any file a second time or follow one area deeper; the schema and a guard in "
            "a caller are fine to check on the way. Read the list to the end unless your budget runs out: what you do not "
            "reach is reported as not read for budget. Then spend what is left on depth where a lead needs it.\n")
    areas = _area_words(out_dir)
    if areas:
        head += (f"This scan covers part of the repository, busiest area first: {areas}. The list below is these areas' "
                 "entry points only: report leads in their code (and in what it calls), not elsewhere.\n")
    if rest:
        head += ("This is a continuation: an earlier hunt of this commit read the other files and its leads are kept. Read only "
                 "these, and report only new leads; the leads already reported:\n" + _already(out_dir) + "\n\nThe files:\n")
    elif done:
        head += f"({len(rows) - len(todo)} file(s) of the plan were read by an earlier pass of this scan and are left out.)\n"
    if carried & {r["file"] for r in rows}:
        head += (f"({len(carried & {r['file'] for r in rows})} file(s) of the plan were read by an earlier scan of this repository and "
                 "did not change since: left out (their earlier leads are listed as carried).)\n")
    tail = f"\n(+{len(todo) - cap} more file(s) past this list: read them too if your budget allows.)\n" if len(todo) > cap else "\n"
    return head + "\n".join(lines) + tail, {"files": len(rows), "listed": min(len(todo), cap), "left_out": len(rows) - len(todo),
                                            "rest": rest}


def _more_section(out_dir: Path, files: list[str]) -> tuple[str, dict]:
    """The reading list of a pass after the planned ones (readmore.py): server files no pass of this commit opened yet."""
    if not files:
        return "", {}
    inv = _inventory(out_dir)
    by = {r["file"]: r for r in plan(inv, _area_keys(out_dir))}
    lines = []
    for f in files:
        r = by.get(f) or {}
        names = (r.get("entry_points") or [])[:3]
        tags = [t for t, on in (("writes", r.get("writes")), ("money", r.get("money"))) if on]
        lines.append(f"- `{f}`" + (" · " + ", ".join(n[:80] for n in names) if names else "") + (" · " + " · ".join(tags) if tags else ""))
    head = ("\n\n## Reading list: server files no earlier pass of this scan opened\n"
            "This is a continuation: earlier passes of this commit read the other files and their leads are kept. Open every "
            "file of this list, in this order, at least once; follow a call into another file only where a lead needs it. Read "
            "the list to the end unless your budget runs out: what you do not reach is reported as not read. Report only new "
            "leads; the leads already reported:\n" + _already(out_dir) + "\n\nThe files:\n")
    return head + "\n".join(lines) + "\n", {"files": len(files), "listed": len(files), "left_out": 0, "rest": True, "more": True}


def _already(out_dir: Path) -> str:
    from . import hunt
    rows = []
    for ld in (hunt.load(out_dir) or {}).get("leads") or []:
        at = ld.get("act_at") or ld.get("write_at") or ld.get("read_at") or ld.get("function_at") or ld.get("entry_point") or ""
        rows.append(f"- {ld.get('id')} {at}: {str(ld.get('title') or '')[:160]}")
    return "\n".join(rows) or "(none)"


def unread(out_dir: Path, read_any: set[str] | None = None, scoped: bool = True) -> dict:
    """What the plan has not read yet: {rows (files no pass opened), entry_points (their count), planned (any stored
    pass carried a plan), per_pass (plan files one pass opened, learned), files}. `scoped`: within the scan's areas
    (sizeplan.py); False: the whole repository's plan."""
    inv = _inventory(out_dir)
    rows = plan(inv, _area_keys(out_dir) if scoped else None)
    reads = pass_reads(out_dir)
    got = read_any if read_any is not None else (set().union(*reads.values()) if reads else set())
    from . import ledger    # read by an earlier scan, unchanged since: carried
    got = set(got) | ledger.read_files(out_dir)
    left = [r for r in rows if r["file"] not in got]
    planned, per = False, []
    for p, name in PASS_FILES.items():
        doc = _load(Path(out_dir) / name)
        if isinstance(doc, dict) and isinstance(doc.get("plan"), dict) and doc["plan"].get("listed"):
            planned = True
            per.append(len({r["file"] for r in rows} & (reads.get(p) or set())))
    learned = [n for n in per if n > 0]
    return {"rows": left, "entry_points": sum(len(r["entry_points"]) for r in left), "planned": planned, "files": len(rows),
            "per_pass": round(sum(learned) / len(learned)) if learned else 0}


def _area_keys(out_dir: Path) -> set | None:
    from . import sizeplan
    return sizeplan.scope_keys(Path(out_dir))


def _area_words(out_dir: Path) -> str:
    from . import sizeplan
    s = sizeplan.scope(Path(out_dir)) or {}
    return "; ".join(f"`{a.get('path')}`" for a in s.get("areas") or [])


def passes_for(files: int, per_pass: int, tool_calls: int) -> int:
    """Hunt passes that read `files` plan files: what a planned pass read so far, else half its tool calls."""
    per = per_pass or max(int(tool_calls) // 2, 1)
    return math.ceil(files / per) if files else 0
