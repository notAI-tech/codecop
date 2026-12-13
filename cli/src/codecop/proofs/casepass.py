"""Case questions: an input or situation the changed logic gets wrong, raised only by a read-only model pass.

No rule raises a Case question. The same read-only pass that asks Filters questions (refine.py: the user's own coding
agent locally, the job's model in a pull-request check; Read, Grep, Glob, confined to the repository; the diff in the
prompt; nothing run, nothing edited) asks it, in ONE call when both gates are on:

  gate      case_gate: the change adds at least CASE_GATE_LINES lines of code in source files that are not tests,
            examples or generated. A change without one costs nothing.
  prompt    at most CASE_MAX asks a change, each citing a line the change touched and naming the concrete input or
            situation (a value, an empty or missing field, a second call, an item at the boundary, two requests at
            once) the new logic gets wrong, what it does with it and what it should do. Also `failure` (a call in the
            changed code that fails or raises midway: swallowed, shown as success, half done) and `access` (a value
            from a request or a user that reaches a read, a write or a path without the check its neighbours apply),
            labelled. Nothing is raised when unsure: most changes get none.
  reading   case_row: strict. The cited line is a line of a repository file the change touched (two lines either
            side); the ask, the input and what it does read as plain text (refine.reworded_ok: no long token, no
            secret's shape, at most two lines; long text is cut to whole sentences); an ask that does not read is
            dropped and counted.

A Case row is a question (kind `check`, check `case`, one state `answer`), not required by default (`case` in the
Required answers list makes it so). Its fingerprint is the cited function's text now (fingerprint_now), so "Says fixed,
but the code did not change" is judged on the code it asks about. Its answer form (rules.FORMS["case"]): the input, what
happens now (path:line), what should happen, result (as intended | fixed | left), why, and a test that shows it or
'none'.
"""

from __future__ import annotations

import re
from pathlib import Path

from . import again as AG, change as CH, rules

CASE_MAX = 3
CASE_GATE_LINES = 3     # added lines of code in source files
NEAR = 2                # lines either side of a touched line a cited line may sit
# not code: a bracket alone, an import, a blank or comment line
NOT_CODE = re.compile(r"^\s*(?:[)\]}>;,]*\s*$|(?:import|from|use|package|export\s+\*|require)\b)")
LOGIC = re.compile(r"(?:^|\s|[({;])(?:if|elif|else|switch|case|match|when|unless|return|raise|throw|try|catch|except|default)\b|"
                   r"==|!=|<=|>=|\s[<>]\s|\?\?|\|\||&&|\band\b|\bor\b|\bnot\b|\bis None\b|\bnil\b|\bnull\b|\bundefined\b|"
                   r"\bisEmpty\b|\bis_empty\b|\.length\b|\blen\(")
NOT_LOGIC = re.compile(r"(^|/)(examples?|benches|benchmarks?|bench|scripts?|fixtures|testdata|mocks?|migrations?|generated|__generated__)(/|$)|"
                       r"(^|/)tests?\.\w+$|_tests?\.\w+$|\.(css|scss|html|svg|sql|graphql|proto)$", re.I)

WHY = "A condition that is right for the inputs the author had in mind is often wrong for the one next to them; tests written with the change rarely try it."
COST = "about 3 minutes: read the cited line with that input in mind; a test where it is cheap"


def case_gate(root: Path, ch: dict, st: dict, added: dict | None = None) -> dict:
    """The cheap text test before the Case pass: {on, lines, files}. On when the change's source files (not tests,
    examples, scripts or generated) add CASE_GATE_LINES or more lines of code (not a bracket alone, an import, a blank or
    a comment): a value computed in one line can be wrong as surely as a condition. `logic`: how many of them hold a
    condition, a comparison, a default, a return or a raise (said, not gated on)."""
    from ..discover import LANG_BY_EXT
    added = added if added is not None else AG._added(root, ch)
    lines, logic, files = 0, 0, []
    for path, rows in added.items():
        ext = "." + path.rsplit(".", 1)[-1] if "." in path else ""
        if NOT_LOGIC.search(path) or (ext not in LANG_BY_EXT and ext not in (".svelte", ".vue")):
            continue
        code = [t for _n, t in rows if not AG.COMMENT.match(t) and not NOT_CODE.match(t)]
        if code:
            lines += len(code)
            logic += sum(1 for t in code if LOGIC.search(t))
            files.append(path)
    return {"on": lines >= CASE_GATE_LINES, "lines": lines, "logic": logic, "files": files[:40]}


CASE_SECTION = """Part {n}: inputs the new logic gets wrong. Look for three kinds of defect only, in the lines this change adds or changes (read the unchanged code they call and the code that calls them):

1. `case`: a concrete input or state for which a changed condition, default, comparison, computed value or ordering of steps gives a result different from what the change sets out to do. You must be able to name the input (a value, an empty or missing field, a second call, an item at the boundary, two requests arriving together) and say what the code does with it and what it should do.
2. `failure`: a call in the changed code that can fail, time out or return nothing (a request, a query, a file, a parse, a lookup) where the failure is swallowed, shown as an empty or successful result, answered with the wrong status, or leaves earlier steps half done. You must cite the call and the line that handles (or does not handle) its failure.
3. `access`: a value that comes from a request, a user or another service and reaches a read, a write, a path, a command, a redirect or a rendered page without the permission, ownership, tenant or validity check that the neighbouring code of the same kind applies. You must cite the line where it enters, the line where it is used, and the neighbour that checks.

Rules for this part:
- Raise an ask ONLY when you have read enough of the code to believe the honest answer is "yes, this is wrong", and you can cite a line the change added or changed. If you cannot, raise nothing. Most changes have nothing: an empty list is the normal answer, and every ask that is not a real defect costs the author time.
- Not these: style, naming, duplication, missing tests, documentation, performance, design preference, or behaviour the change's own words say is intended.
- At most {most} asks of these kinds, the surest first. Write each as one pointed question to the author (do not state the fix), one or two sentences on one line, at most 300 characters, with the file:line it is about; put the input in "input", what the code does with it in "does" and what it should do in "should"."""


def fingerprint_now(root: Path, row: dict) -> str:
    """The text of the function around the cited line as it is now (found again by its line's text when lines moved
    above it): a `fixed` with this unchanged since the question was first listed is flagged. "" when unreadable."""
    from . import items as IT
    path = row.get("file") or ""
    try:
        lines = (Path(root) / path).read_text(errors="replace").splitlines()
    except OSError:
        return IT.sha("case", "gone", row.get("anchor") or "")[:16]
    anchor = row.get("anchor") or ""
    line = int(row.get("line") or 0)
    if anchor and not (0 < line <= len(lines) and " ".join(lines[line - 1].split()) == anchor):
        hits = [i + 1 for i, t in enumerate(lines) if " ".join(t.split()) == anchor]
        line = min(hits, key=lambda n: abs(n - line)) if hits else 0
    if not line:        # the cited line is gone: the code there changed
        return IT.sha("case", "changed", anchor, len(lines))[:16]
    span = IT._enclosing(Path(root), {}, path, line) or (max(line - 5, 1), min(line + 5, len(lines)))
    return IT.sha("case", " ".join("\n".join(lines[span[0] - 1:span[1]]).split()))[:16]


def _text(raw, most: int = 400) -> str:
    from . import refine as RF
    t = AG.whole_sentences(str(raw or ""), most) if str(raw or "").count("\n") <= 1 else ""
    return t if t and RF.reworded_ok(t) else ""


def case_row(root: Path, ch: dict, ask: dict, source: str) -> dict | None:
    """One Case ask of the pass as a question row, read strictly, or None: its kind is one of rules.CASE_KINDS; it
    cites a line of a repository file the change touched (within NEAR lines); the question, the input and what the code
    does read as plain text (refine.reworded_ok)."""
    if not isinstance(ask, dict):
        return None
    kind = str(ask.get("kind") or "case").strip().lower()
    if kind not in rules.CASE_KINDS:
        return None
    got = rules.cites(" ".join(str(ask.get("where") or "").split()))
    text, inp = _text(ask.get("ask")), _text(ask.get("input"), 300)
    if not got or not text or "?" not in text or not inp:
        return None
    path, lines = got[0]
    path = path.lstrip("./") if not path.startswith("../") else path
    if ".." in Path(path).parts or Path(path).is_absolute():
        return None
    f = next((x for x in ch.get("files") or [] if x.get("path") == path), None)
    nums = [int(x) for x in re.findall(r"\d+", lines)][:4]
    if f is None or not nums or f.get("status") == "deleted":
        return None
    first, last = min(nums), max(nums)
    if not CH.touched(f, first - NEAR, last + NEAR) and not (f.get("untracked") or f.get("status") == "added"):
        return None
    try:
        body = (Path(root) / path).read_text(errors="replace").splitlines()
    except OSError:
        return None
    if not 0 < first <= len(body):
        return None
    anchor = " ".join(body[first - 1].split())
    does, should, why = _text(ask.get("does"), 300), _text(ask.get("should"), 300), _text(ask.get("why"), 300)
    row = {"id": AG.check_id("case", path, anchor or str(first), kind), "check": "case", "file": path, "line": first, "where": f"{path}:{first}",
           "symbol": "", "ask": text, "rule_ask": text, "why": WHY, "cost": COST, "evidence": "", "tier": 1,
           "score": 8 if str(ask.get("sure") or "").lower() == "high" else 6, "case_kind": kind, "anchor": anchor,
           "slot": AG.sha("check-slot", "case", path, anchor)[:16], "source": source,
           **({"input": inp} if inp else {}), **({"does": does} if does else {}), **({"should": should} if should else {}),
           **({"sharp_why": why} if why else {})}
    row["fingerprint"] = fingerprint_now(root, row)
    return row


def section(fm_on: bool, case_on: bool) -> str:
    """The Case part of the pass's prompt ("" when its gate is off)."""
    return CASE_SECTION.format(n=2 if fm_on else 1, most=CASE_MAX) if case_on else ""
