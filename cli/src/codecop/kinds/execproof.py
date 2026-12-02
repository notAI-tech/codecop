"""What the loop and setup kinds share about runs in the exec container (exec.py): the outcome of a run that did not
happen or did not finish, and `ran` for the proof."""

from __future__ import annotations

from . import outcome

STEPS = {"exec_level": "raise [exec] level to snippets (the console's Code execution settings, --exec-level, or your config)",
         "exec_refused": "", "exec_could_not_run": "", "budget_reached": "raise [exec] max_runs or max_seconds"}


def failed(kind: str, r: dict) -> dict:
    """The not-judged outcome of an exec run (r from exec.Exec.run, or {reason, code} from lifting)."""
    reason = r.get("reason") or "exec_could_not_run"
    ev = {"code": r.get("code") or ""}
    if (r.get("ran") or {}).get("missing"):
        ev["missing"] = list(r["ran"]["missing"])[:5]
    if r.get("why"):
        ev["why"] = str(r["why"])[:80]
    return outcome(kind, "not_judged", reason, source="claimed", evidence=ev, next_step=STEPS.get(reason, ""))


def ran_of(r: dict, spans: dict | None) -> dict:
    ran = dict(r.get("ran") or {})
    if spans:
        ran["spans"] = spans
        first = next(iter(spans.items()))
        ran["file"], ran["lines"] = first[0], [first[1][0][0], first[1][-1][1]]
    return ran
