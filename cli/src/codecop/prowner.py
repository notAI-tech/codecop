"""Whose a finding or a lead is on a pull request: the change's own, or already in the code.

It is the change's when a line on its cited path is changed code: its own lines (the statement, the act, read or write
line) or a call on the path from an entry point to it (a hunt lead's `entry_point` and `more_at`, a statement's entry
points). A new caller or entry point is changed code, so a bug the change makes reachable is the change's even when its
own lines are old. When only other lines of the function holding them changed ('changed_function'), the bug is older:
a problem in a function the change touches. It is read and proved first like the change's own, but never blamed on it
(`blames`).

A finding the base run also reported (same fingerprint) is the change's only when the change gave it a new way in: a
cited path line on changed code whose entry point or file the base finding's path did not have.

The changed lines come from the diff (`ci compare`) or from hunt_scope.json (huntscope.py) during the scan; the functions
holding them from hunt_scope.json. The scan spends on the change's own leads and findings first (prover.pick,
generalprove.pick, sceptic.apply, likely.apply).
"""

from __future__ import annotations

import json
from pathlib import Path

OWN = ("act_at", "write_at", "read_at", "function_at")
CORE = ("changed", "changed file")
FUNCTION = "has changed lines"


def _at(text) -> tuple[str, int]:
    f, _, line = str(text or "").rpartition(":")
    return f, int(line) if line.isdigit() else 0


def _hit(file: str, first: int, last: int, ranges: dict) -> bool:
    if not file or not first:
        return False
    for f, rs in ranges.items():
        if f == file or file.endswith("/" + f) or f.endswith("/" + file):
            return any(a <= last and b >= first for a, b, *_ in rs)
    return False


def scope(out_dir: Path | None, lines: dict | None = None) -> dict | None:
    """{lines: {file: [(first, last)]}, functions: {file: [(first, last)]}}: `lines` the diff's when given, else the scan's
    changed places; None when neither says what changed (a full scan)."""
    from . import huntscope
    s = huntscope.load(out_dir) if out_dir is not None else None
    places = (s or {}).get("places") or {}
    fns = {f: [(a, b) for a, b, why, *_ in ps if why == FUNCTION] for f, ps in places.items()}
    if lines is None:
        if s is None:
            return None
        lines = {f: [(a, b) for a, b, why, *_ in ps if why in CORE] for f, ps in places.items()}
    return {"lines": lines, "functions": {f: r for f, r in fns.items() if r}}


def leads(out_dir: Path | None) -> dict[str, dict]:
    """{lead id: lead} of the out dir's hunts (hunt.json holds every pass's leads)."""
    try:
        doc = json.loads((Path(out_dir) / "hunt.json").read_text()) if out_dir is not None else {}
    except (OSError, ValueError):
        return {}
    return {str(ld.get("id")): ld for ld in doc.get("leads") or [] if isinstance(ld, dict) and ld.get("id")}


def lead_of(f: dict, by_id: dict[str, dict]) -> dict | None:
    ref = f.get("hunt") or f.get("lead")
    return by_id.get(str(ref)) if isinstance(ref, str) else None


def _path(f: dict | None, ld: dict | None) -> list[tuple[str, int, str]]:
    """(file, line, key) of the calls on the cited path: a lead's entry point and more_at, a statement's entry points.
    The key names the way in (an entry point's name, else the file), to compare with the base's path."""
    out = []
    for x in [(ld or {}).get("entry_point"), *((ld or {}).get("more_at") or [])]:
        if x:
            file, line = _at(x)
            out.append((file, line, file))
    site = (f or {}).get("site") if isinstance((f or {}).get("site"), dict) else {}
    origin = (f or {}).get("origin") if isinstance((f or {}).get("origin"), dict) else {}
    for e in list(origin.get("entry_points") or []) + list(site.get("origins") or []):
        if isinstance(e, dict) and e.get("file") and isinstance(e.get("line"), int):
            out.append((str(e["file"]), e["line"], f"{e['file']}#{e.get('name') or ''}"))
    return out


def blames(why_: str) -> bool:
    """Whether a why() answer makes a finding the change's own: a line it cites, or a call on its path, is changed code.
    'changed_function' (only other lines of its function changed) is an older problem in a touched function."""
    return why_ in ("changed_lines", "changed_path", "not_in_base")


def lead_why(ld: dict, sc: dict | None) -> str:
    """'changed_lines', 'changed_function', 'changed_path' or '' (not the change's) for a hunt lead."""
    if sc is None:
        return "changed_lines"      # no change to judge by: everything is in scope
    own = [_at(ld[k]) for k in OWN if ld.get(k)]
    if any(_hit(file, n, n, sc["lines"]) for file, n in own):
        return "changed_lines"
    if any(_hit(file, n, n, sc["functions"]) for file, n in own):
        return "changed_function"
    if any(_hit(file, n, n, sc["lines"]) for file, n, _ in _path(None, ld)):
        return "changed_path"
    return ""


def why(f: dict, sc: dict | None, by_id: dict[str, dict] | None = None, last: int | None = None) -> str:
    """The same for a finding: its site (first to `last` line), the function holding it, its lead's lines, its path."""
    if sc is None:
        return "changed_lines"
    site = f.get("site") if isinstance(f.get("site"), dict) else {}
    file, line = str(site.get("file") or ""), site.get("line") if isinstance(site.get("line"), int) else 0
    if _hit(file, line, max(line, last or 0), sc["lines"]):
        return "changed_lines"
    ld = lead_of(f, by_id or {})
    got = lead_why(ld, sc) if ld else ""
    if got:
        return got
    if _hit(file, line, line, sc["functions"]):
        return "changed_function"
    if any(_hit(pf, n, n, sc["lines"]) for pf, n, _ in _path(f, None)):
        return "changed_path"
    return ""


def new_way_in(head: dict, base: dict, sc: dict | None, head_leads: dict | None = None, base_leads: dict | None = None) -> bool:
    """A finding the base also has: the change's when a call on its cited path is changed code and that way in (entry
    point or file) is not on the base finding's path."""
    if sc is None:
        return False
    had = {k for _, _, k in _path(base, lead_of(base, base_leads or {}))}
    return any(_hit(file, n, n, sc["lines"]) and k not in had for file, n, k in _path(head, lead_of(head, head_leads or {})))


def split(items: list, key) -> tuple[list, list]:
    """(the change's own items, the others), order kept; `key(item)` is true for the change's."""
    mine, rest = [], []
    for x in items:
        (mine if key(x) else rest).append(x)
    return mine, rest


def one_per_bug(rows: list[dict], by_id: dict[str, dict]) -> list[dict]:
    """Rows whose hunt leads (`lead`) are the same bug read by two passes (likely._twin) are one row: the first, with
    the others' labels in `also`."""
    from .likely import _twin
    kept: list[dict] = []
    for r in rows:
        ld = by_id.get(str(r.get("lead") or ""))
        twin = None
        for k in kept if ld else ():
            other = by_id.get(str(k.get("lead") or ""))
            if other and other is not ld and (_twin(ld, [other]) or _twin(other, [ld])):
                twin = k
                break
        if twin is None:
            kept.append(r)
        else:
            twin["also"] = twin.get("also", []) + [r.get("finding")]
    return kept


def not_proved(sc: dict | None, ld: dict, settings: dict) -> str:
    """'' or why a pull request's scan does not prove a lead: it is not the change's (`[hunt] pr_prove_near` proves it)."""
    if sc is None or settings.get("pr_prove_near") or lead_why(ld, sc):
        return ""
    return (f"not this change's: no line it cites is changed code ([hunt] pr_prove_near = true proves it; "
            f"or codecop prove --lead {ld.get('id')})")


def money_left(runner, step: str, items: int) -> bool:
    """Whether the run's budget, without the bump, still covers one more call of `step` about `items` items: what an
    item that is not the change's is asked with."""
    run = getattr(runner, "run_", None)
    left = run.left(step) if run is not None else None
    if left is None:
        return True
    return left >= max(run.estimator.range(step, items)[1], float(run.settings.get("min_call_usd") or 0.0))
