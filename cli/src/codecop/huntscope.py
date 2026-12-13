"""What the hunts (hunt.py, generalhunt.py, checklist.py) and the likely tier (likely.py) cover.

Kinds: a pass runs only when the scan's kinds (`--only`, `--skip`) hold one that measures its leads (KINDS): the database
pass feeds the transaction kind and its prover; the general and checklist passes feed the general prover (transaction's
stage) and the loop and calls kinds' rules. `codecop scan --only regex` hunts nothing and reviews no lead.

A pull request (`codecop scan --changed-since`): the hunts read the change, not the repository. The places are the changed
lines, the functions they are in, and the functions one call away (callers and callees, the call graph of changed.py).
The prompts list them; a lead none of whose own lines (act, write, read, function) is in one, and that cites no changed
line on its path, is kept apart in hunt.json `out_of_scope`, never measured, proved or reviewed. The scope is written to `<out>/hunt_scope.json` (removed by a full
scan), so every pass, the provers, the tier and a later `codecop report` read the same one, and a stored hunt of another
scope is not reused. A change with no code in it hunts nothing. `[hunt] pr_whole_repo = true`: a pull request hunts the
whole repository, as a full scan does.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

FILE = "hunt_scope.json"
KINDS = {"hunt": ("transaction",), "general": ("transaction", "loop", "calls")}
OWN_LINES = ("act_at", "write_at", "read_at", "function_at")


def wanted(kinds, pass_: str | None = None) -> bool:
    """Whether the kinds of this scan (None: every kind) want this pass (hunt, general), or any pass. `--parts`
    (scanparts.py) also picks the passes: the database hunt is the database part's, the general pass the code part's."""
    from . import scanparts
    names = None if kinds is None else set(kinds)
    return any((names is None or names & set(k)) and scanparts.pass_on(p) for p, k in KINDS.items() if pass_ in (None, p))


def load(out_dir: Path) -> dict | None:
    try:
        doc = json.loads((Path(out_dir) / FILE).read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) and isinstance(doc.get("places"), dict) else None


def key(out_dir: Path) -> str:
    """'' for a whole-repository hunt; else the scope's hash. A stored pass is reused only for the same key."""
    return str((load(out_dir) or {}).get("key") or "")


def runs(out_dir: Path, kinds, pass_: str | None = None) -> bool:
    """The pass runs in this scan: its kinds are chosen and, on a pull request, the change has code to read."""
    s = load(out_dir)
    return wanted(kinds, pass_) and (s is None or bool(s.get("code_places")))


_MEMO: dict[tuple, dict] = {}      # one change's places per process: every engine of a scan asks the same question


def compute(root: Path, active: dict, inventory: dict | None = None) -> dict:
    """The places of a change (changed.ACTIVE): {file: [[first, last, why, function name]]}. A changed code file whose
    language has no call graph is a place as a whole; a call site reading a table whose definition changed
    (changed.REASONS) brings its function in. Computed once per process and change: the second engine of a scan (or an
    engine forked after multi.py computed it) does not build the call graph again."""
    key = (str(root), active.get("ref"), active.get("base"), active.get("head"), (inventory or {}).get("generated_at"),
           tuple(active.get("site_ids") or ()))
    if key not in _MEMO:
        _MEMO.clear()
        _MEMO[key] = _compute(root, active, inventory)
    return json.loads(json.dumps(_MEMO[key]))


def _compute(root: Path, active: dict, inventory: dict | None = None) -> dict:
    from . import changed
    from .discover import LANG_BY_EXT, list_files

    _base, lines = changed.changed_lines(root, active["ref"])
    places: dict[str, list[list]] = {f: [[a, b, "changed", ""] for a, b in r] for f, r in lines.items() if r}
    got = changed.last_graph()
    graph = True
    if got is None and changed.has_code(lines):
        try:
            got = changed.graph(root, list_files(root))
            changed.last_graph()
        except Exception:       # noqa: BLE001 -- no graph: the changed files as a whole, and said so
            graph = False
    tables = [(s["file"], s["line"]) for s in (inventory or {}).get("call_sites") or []
              if (active.get("reasons") or {}).get(s.get("id")) == "table_definition_changed"]
    start, near = set(), {}
    if got is not None:
        ix, _langs, callers = got
        for f, ranges in lines.items():
            for a, b in ranges:     # the innermost functions holding the lines, not a factory or class around them
                hit = [fn for fn in ix.by_file.get(f, ()) if not fn.module and fn.start <= b and fn.end >= a]
                start |= {fn.id for fn in hit if not any(g is not fn and fn.start <= g.start and g.end <= fn.end
                                                         and (g.start, g.end) != (fn.start, fn.end) for g in hit)}
        for callee, who in callers.items():
            for caller in who:
                if callee in start and caller not in start:
                    near.setdefault(caller, "calls the changed code")
                if caller in start and callee not in start:
                    near.setdefault(callee, "called by the changed code")
        for f, line in tables:
            fn = ix.at_line(f, line)
            if fn is not None and not fn.module and fn.id not in start:
                near.setdefault(fn.id, "reads a table whose definition changed")
        for fid in start:
            fn = ix.fns[fid]
            places.setdefault(fn.file, []).append([fn.start, fn.end, "has changed lines", fn.name])
        held = [ix.fns[fid] for fid in start]
        for fid, why in near.items():
            fn = ix.fns[fid]
            around = any(h.file == fn.file and fn.start <= h.start and h.end <= fn.end for h in held)
            if not fn.module and not fn.test and not around:   # a factory or class around the change is not one call away
                places.setdefault(fn.file, []).append([fn.start, fn.end, why, fn.name])
    for f in lines:
        known = got is not None and any(not fn.module for fn in got[0].by_file.get(f, ()))
        if LANG_BY_EXT.get(os.path.splitext(f)[1]) and not known:
            places[f] = [[1, _length(root / f), "changed file", ""]]
    for f in places:
        places[f].sort()
    code = sum(1 for f in places if LANG_BY_EXT.get(os.path.splitext(f)[1]))
    return {"mode": "changed_since", "ref": active["ref"], "base": active.get("base"), "head": active.get("head"),
            "call_graph": graph, "files": len(places), "code_places": code, "functions_changed": len(start),
            "functions_near": sum(1 for ps in places.values() for p in ps if p[2] not in ("changed", "has changed lines", "changed file")),
            "places": places,
            "key": hashlib.sha256(json.dumps(places, sort_keys=True).encode()).hexdigest()[:16]}


def _length(path: Path) -> int:
    try:
        with open(path, "rb") as fh:
            return max(sum(1 for _ in fh), 1)
    except OSError:
        return 1


def record(root: Path, out_dir: Path, settings: dict) -> dict | None:
    """hunt_scope.json for a --changed-since scan (unless `[hunt] pr_whole_repo`), removed for any other; the stored
    leads are trimmed to it (hunt.save). Returns the scope."""
    from . import changed, hunt
    path = Path(out_dir) / FILE
    if changed.ACTIVE is None or settings.get("pr_whole_repo"):
        changed.last_graph()
        path.unlink(missing_ok=True)
        return None
    try:
        inventory = json.loads((Path(out_dir) / "inventory.json").read_text())
    except (OSError, ValueError):
        inventory = None
    scope = compute(Path(root).resolve(), changed.ACTIVE, inventory)
    path.write_text(json.dumps(scope, indent=1, ensure_ascii=False))
    doc = hunt.load(out_dir)
    if doc is not None:
        hunt.save(out_dir, doc)
    return scope


def describe(scope: dict) -> str:
    if scope.get("mode") == "path":
        return f"hunts: one path ({scope['entry_point']}: {scope['functions']} function(s) in {scope['files']} file(s))"
    if not scope.get("code_places"):
        return "hunts: the change holds no code; not asked"
    whole = sum(1 for ps in scope["places"].values() for p in ps if p[2] == "changed file")
    return (f"hunts: the change only ({scope['files']} file(s): the changed lines, {scope['functions_changed']} function(s) "
            f"holding them, {scope['functions_near']} one call away"
            + (f"; {whole} changed file(s) read whole, no call graph for their language" if whole else "") + ")"
            + ("" if scope["call_graph"] else "; the call graph could not be built"))


def prompt(out_dir: Path) -> str:
    """The prompt's scope section, or '' for a whole-repository hunt."""
    s = load(out_dir)
    if s is None:
        return ""
    if s.get("mode") == "path":
        return path_prompt(s)
    rows = []
    for f, ps in sorted(s["places"].items()):
        rows.append(f"- `{f}`: " + "; ".join(f"lines {a}-{b} ({f'`{name}`, ' if name else ''}{why})" for a, b, why, name in ps))
    return ("\n\n## Scope: one change (a pull request)\nThis scan checks a change, not the whole repository. This replaces "
            "\"start from entry points\": read the places below (the changed lines, the functions that hold them, and the "
            "functions one call away), and only what you need to judge them (the schema, a guard in a caller). Report only "
            "leads whose own lines (`act_at`, `write_at`, `read_at` or `function_at`) are inside one of these places, or whose "
            "statement the changed code reaches through a call not listed here (then cite the changed line in `more_at`). A "
            "lead elsewhere is dropped, so do not spend reads on the rest of the repository. No lead is a fine answer.\n"
            + "\n".join(rows) + "\n")


def path_prompt(s: dict) -> str:
    """One path (`codecop hunt --path`, pathprofile.py): the functions on its hops and its profile."""
    rows = [f"- `{f}`: " + "; ".join(f"lines {a}-{b} (`{name}`)" for a, b, _why, name in ps) for f, ps in sorted(s["places"].items())]
    return ("\n\n## Scope: one path\nThis pass reads one entry point and everything it runs, not the whole repository. This "
            "replaces \"start from entry points\": read the path end to end, from the handler down every hop listed below, in "
            "the order a request runs it. Look first for repeated work (the same reads run again per item, per round of a "
            "loop, per page, per poll of a timer, or twice in one request), unbounded reads (a whole table, tenant or history "
            "read to keep a few rows), and work redone on every call that could be done once; then anything else you see on "
            "this path. Say how often each runs per request or per minute from what the code shows, and cite the lines. The "
            "baselines below were measured on synthetic test data: judge size from the code and the schema, not from the row "
            "counts alone. Report only leads whose own lines are inside one of the functions listed (a lead elsewhere is "
            "dropped). No lead is a fine answer.\n\n### The path's profile (stored data, no model)\n" + str(s.get("profile") or "")
            + "\n\n### Functions on the path\n" + "\n".join(rows) + "\n")


def _at(text) -> tuple[str, int]:
    f, _, line = str(text or "").rpartition(":")
    return f, int(line) if line.isdigit() else 0


CORE = ("changed", "has changed lines", "changed file")


def inside(lead: dict, scope: dict) -> bool:
    """A lead's own lines (else its entry point) are in a place, or a line it cites on its path is in the changed code
    itself (a statement in a callee the call graph could not link, reached from the changed function)."""
    def hit(at, whys=None) -> bool:
        f, n = _at(at)
        return any(a <= n <= b and (whys is None or why in whys) for a, b, why, *_ in scope["places"].get(f, ()))
    own = [lead[k] for k in OWN_LINES if lead.get(k)] or [x for x in [lead.get("entry_point")] if x]
    return any(hit(x) for x in own) or any(hit(x, CORE) for x in [lead.get("entry_point"), *(lead.get("more_at") or [])] if x)


def trim(out_dir: Path, doc: dict) -> dict:
    """hunt.json's leads inside the scope (in place); the others listed in `out_of_scope`. Nothing without a scope."""
    s = load(out_dir)
    if s is None or not isinstance(doc.get("leads"), list):
        return doc
    keep, gone = [], {(o.get("id"), o.get("title")): o for o in doc.get("out_of_scope") or [] if isinstance(o, dict)}
    for ld in doc["leads"]:
        if inside(ld, s):
            keep.append(ld)
        else:
            at = next((ld[k] for k in OWN_LINES + ("entry_point",) if ld.get(k)), "")
            gone[(ld.get("id"), ld.get("title"))] = {"id": ld.get("id"), "title": ld.get("title"), "at": at}
    doc["leads"] = keep
    if gone:
        doc["out_of_scope"] = list(gone.values())
    return doc
