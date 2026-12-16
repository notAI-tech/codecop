"""Checks: what a scan could not settle, written for the coding agent that works in the repository (docs/learnings.md, Checks).

A check wraps one open point of one finding: the size nobody stated behind a possible fix (the question of expected.py),
an answer the review of the code could not give, a measured problem with no fix, a flag whose evidence asks something,
and anything odd the review noticed on the way (`noticed`, labelled N-). `derive` reads finished findings only, so it
replays on a stored out dir. Each check has a stable id (the finding's id and the kind of question), where to look, what
was measured, what is not known, the answers taken and what happens after each.

Local answers live in `<out>/check_answers.json` (user data: `derive` never rewrites it); a size or a reason is also saved
as a learning, which is what the next scan reads. The server keeps its own state and thread per check (repo/checks.py).
"""

from __future__ import annotations

import hashlib
import json
import re
import textwrap
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .fixgroups import TRADE_OFF_REASONS     # a fix measured that costs elsewhere: not "found no fix"

FILE = "checks.json"
ANSWERS_FILE = "check_answers.json"
DEFAULTS = {"enabled": True, "max_per_run": 200, "snippet_lines": 3, "message_width": 60}
SNIPPET_MAX = 12
SEVERITY = {"critical": 4, "high": 3, "medium": 2, "low": 1}
HEAT = {"hot": 30, "warm": 20, "unknown": 10, "cold": 0}
# source -> (words on the row, weight in the order)
SOURCES = {"possible_fix": ("Possible fix", 9), "review": ("Review of the code", 7), "no_fix_yet": ("Problem, no fix yet", 5),
           "flag": ("Flagged", 3), "refactor": ("Refactor question", 6), "noticed": ("Noticed while reading", 2)}
UNITS = {"body_bytes": "bytes", "text_chars": "characters", "file_bytes": "bytes", "items": "items", "rows": "rows",
         "concurrency": "requests", "workers": "workers", "calls_per_day": "calls a day", "load_ms": "ms",
         "image_pixels": "pixels"}
# what the review could not answer, as a question someone who knows the code can answer with a line
REVIEW_ASK = {
    "use": "Does the fix keep everything the code does with the result?",
    "exists": "Is this fix already there under another name or in another place?",
    "runs": "Does this code run on a server or in a job, not only in tests or a browser?",
    "variants": "Is the fix still right under the branches and filters that were not measured?",
    "value": "Does this path run often enough, or on enough data, for the saving to matter?",
    "deliberate": "Is it fine to remove what the code does here on purpose?",
}
REVIEW_SAID = {("use", "changes_behaviour"): "the fix changes what the code does with the result",
               ("variants", "yes"): "the fix is not right under a branch or filter that was not measured"}
# flag-only outcomes whose evidence asks something: reason -> (kind of question, value key)
FLAGS = {"calls.no_stand_in": ("size", "items"), "calls.no_timeout_flag_only": ("yes_no", ""),
         "calls.timeout_not_visible": ("yes_no", ""), "migration.size_not_known": ("size", "rows"),
         # the flag carries its own question (`check`) and fix words (`fix`) in its evidence
         "dbshape.substring_flag_only": ("ask", ""), "dbshape.fulltext_flag_only": ("ask", ""),
         "dbshape.client_cap_needs_table_size": ("size", "rows"), "dbshape.code_limit_over_sandbox": ("size", "rows"),
         # the owner's tenancy rule: yes keeps the proposal (evidence.proposal) as a decision learning, no rejects it
         "dbshape.tenancy_rule_proposed": ("scope", ""),
         # a general lead measured and reviewed whose behaviour a test of the repository asserts (generalprove.py)
         "transaction.test_pins_it": ("ask", ""),
         # a lead measured and reviewed whose intended result nothing in the repository states (prover.py, generalprove.py)
         "transaction.intent_not_stated": ("ask", "")}


def settings_of(config: dict | None) -> dict:
    """The `[checks]` table of codecop.toml over the defaults."""
    cfg = (config or {}).get("checks") if isinstance((config or {}).get("checks"), dict) else {}
    out = dict(DEFAULTS)
    if "enabled" in cfg:
        out["enabled"] = cfg["enabled"] is not False
    for key in ("max_per_run", "snippet_lines", "message_width"):
        v = cfg.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            out[key] = v
    out["snippet_lines"] = min(out["snippet_lines"], SNIPPET_MAX)
    return out


def key_of(finding_id: str, qkind: str) -> str:
    return "ck" + hashlib.sha256(f"{finding_id}\n{qkind}".encode()).hexdigest()[:10]


def _num(v: Any) -> str:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "?"
    for unit, size in (("M", 1_000_000), ("K", 1_000)):
        if x >= size * 10:
            return f"{x / size:.3g}{unit}"
    return f"{x:,.0f}"


def _cut(text: Any, n: int) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[:n - 1].rstrip() + "…"


def _sentence(text: Any, n: int = 400) -> str:
    s = _cut(text, n)
    if not s:
        return ""
    s = s[0].upper() + s[1:]
    return s if s[-1] in ".?!…" else s + "."


def snippet(root: Path | None, file: str, lines: list[int], around: int, fallback: str = "") -> list[list]:
    """[[line, text]] of the named lines (each with `around - 1` lines before it), from the source when it is here, else
    the line the finding itself kept. Never more than SNIPPET_MAX lines, each cut."""
    out: list[list] = []
    try:
        p = (Path(root) / file).resolve() if root and file else None
        src = p.read_text(errors="replace").splitlines() if p and Path(root).resolve() in p.parents else []
    except (OSError, ValueError):
        src = []
    seen: set[int] = set()
    for n in lines:
        for i in range(max(1, n - max(around, 1) + 1), n + 1):
            if 1 <= i <= len(src) and i not in seen and len(out) < SNIPPET_MAX and (src[i - 1].strip() or i == n):
                seen.add(i)
                out.append([i, src[i - 1].rstrip().expandtabs(4)])
    indent = min((len(t) - len(t.lstrip()) for _, t in out if t.strip()), default=0)
    out = [[i, t[indent:][:200]] for i, t in out]
    if not out and fallback and lines:
        out = [[lines[0], str(fallback).strip()[:200]]]
    return out


def _line_of(ref: str) -> tuple[str, int]:
    m = re.match(r"^\s*([^\s:]+):(\d+)", str(ref or ""))
    return (m.group(1), int(m.group(2))) if m else ("", 0)


def _measured(f: dict) -> str:
    """What was measured, in the finding's own words: its summary and the same-output check."""
    same = ((f.get("proof") or {}).get("sameness") or {}) if isinstance(f.get("proof"), dict) else {}
    held = f"Same output on {same['basis']}." if same.get("held") is True and same.get("basis") else ""
    from . import precision
    said = f.get("summary") or precision.possible_words(f) or f.get("title")
    return " ".join(x for x in (_sentence(said), held) if x)


def _base(f: dict, qkind: str, source: str) -> dict:
    site = f.get("site") if isinstance(f.get("site"), dict) else {}
    fid = str(f.get("id") or "")
    heat = (f.get("heat") or {}).get("level") if isinstance(f.get("heat"), dict) else ""
    return {"key": key_of(fid, qkind), "label": str(f.get("finding") or fid), "finding": fid, "kind": str(f.get("kind") or "query"),
            "source": source, "qkind": qkind, "file": str(site.get("file") or ""), "lines": [int(site.get("line") or 0)],
            "symbol": str(site.get("symbol") or ""), "measured": _measured(f),
            "rank": SEVERITY.get(str(f.get("severity")), 1) * 100 + HEAT.get(str(heat), 10) + SOURCES[source][1]}


def _size_check(f: dict, source: str, questions: dict[str, dict]) -> dict | None:
    from . import expected
    o = f.get("outcome") or {}
    ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
    sb = (f.get("proof") or {}).get("sized_by") if isinstance((f.get("proof") or {}).get("sized_by"), dict) else {}
    ask = str(sb.get("question") or ev.get("question") or "")
    q = questions.get(ask)
    c = _base(f, "size", source)
    if q is not None:
        key, about = str(q.get("key") or ""), str(q.get("about") or "")
        unit = UNITS.get(key, "")
        where = about.split(":", 1)[-1] if ":" in about else (about or "this repository")
        c.update(ask=ask, value_key=key, about=about, unit=unit, default=q.get("default"),
                 question=f"{expected.KEY_WORDS.get(key, key)} for {where}?",
                 unknown=f"The largest size that reaches this line. {_sentence(q.get('why_code') or 'no limit found in the code')}",
                 accepts=[f"a size in {unit}, with the file:line that enforces it", '"no limit"'])
        mf = ev.get("matters_from") if isinstance(ev.get("matters_from"), dict) else {}
        small = mf.get(unit) or mf.get("chars") or mf.get("items") or mf.get("bytes")
        at = sb.get("judged_at") or ev.get("at_chars")
        c["after"] = ((f"{_num(at)} {unit} or more reachable: proven fix. " if at else "A size where the saving matters: proven fix. ")
                      + (f"Under {_num(small)} {unit}: too small to matter." if small else "A small size: too small to matter."))
        if at:
            c["proven_from"] = at
        return c
    if not ev.get("question"):
        return None
    # the review of the code asked for the size in its own words: no value key, so the answer is kept as a note
    c.update(question=_cut(ev["question"], 160), unit="", unknown="How large this gets in production. The code does not say.",
             accepts=["a size with its unit, with the file:line that enforces it", '"no limit"'],
             after="A size where the saving matters: the next review can call it proven. A small one: too small to matter.")
    return c


def _review_check(f: dict, question: str, told: dict) -> dict:
    c = _base(f, question, "review")
    file, line = _line_of(told.get("evidence"))
    if file and file == c["file"] and line and line not in c["lines"]:
        c["lines"].append(line)
    said = REVIEW_SAID.get((question, told.get("answer")))
    # the review answered with a line: the owner confirms or corrects that answer, not the question it already answered
    ask = f"The review says {said} ({told['evidence']}): is that right?" if said and file and line else None
    c.update(question=ask or REVIEW_ASK.get(question, "Is this fix right here?"),
             unknown=_sentence(told.get("note")) or "The review of the code could not tell.",
             accepts=["yes or no, with the file:line that shows it", "not a problem, with the reason"],
             after="A line that shows it: checked on the next scan, then the fix is proven or set aside.",
             review_ref=str(told.get("evidence") or ""))
    return c


def of_finding(f: dict, questions: dict[str, dict]) -> list[dict]:
    """The checks one finished finding gives (none for most)."""
    from . import precision, sceptic
    o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
    ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
    reason, state = str(o.get("reason") or ""), str(o.get("state") or "")
    rv = f.get("review") if isinstance(f.get("review"), dict) else {}
    out: list[dict] = []
    from .showgate import measured
    if reason in FLAGS and FLAGS[reason][0] != "scope" and not measured(f):
        reason = ""         # an owner question only about an item with a measurement (showgate.py); tenancy keeps its own rule
    if precision.is_possible(o):
        c = _size_check(f, "possible_fix", questions)
        if c:
            out.append(c)
    elif reason == sceptic.NOT_PROVEN and isinstance(ev.get("review"), dict):
        out.append(_review_check(f, str(ev["review"].get("question") or "variants"), ev["review"]))
    elif reason == sceptic.NOT_REVIEWED and ev.get("why") == "answer_without_evidence" and isinstance(rv.get("answers"), dict):
        _, question = sceptic.verdict(rv["answers"])
        if question and _changes_a_verdict(f, rv["answers"], question):
            out.append(_review_check(f, question, rv["answers"].get(question) or {}))
    elif reason in FLAGS and FLAGS[reason][0] == "scope":
        if isinstance(ev.get("proposal"), dict) and ev.get("check"):
            c = _base(f, "scope", "flag")
            p = ev["proposal"]
            c.update(question=_cut(ev["check"], 290), unknown=_sentence(ev.get("why"), 400), proposal=p,
                     accepts=[f"yes: every statement on these tables must filter by {p.get('column')}, and the set-aside paths may read across accounts",
                              f"no: these tables are not split by {p.get('column')}"],
                     after=_cut(ev.get("fix") or "", 400))
            out.append(c)
    elif reason in ("transaction.intent_not_stated", "transaction.test_pins_it") and ev.get("check"):
        c = _base(f, "intended", "flag")
        c.update(question=_cut(ev["check"], 290), measured=_cut(ev["check"], 290),
                 unknown="Whether the observed behavior is intended.",
                 accepts=["intended, with a reason", "not intended, with a reason"],
                 after="If the contract is unclear, leave this open. An intended result saves the reason as a decision.")
        out.append(c)
    elif reason in FLAGS and FLAGS[reason][0] == "ask":
        if ev.get("check"):
            c = _base(f, "ask", "flag")
            c.update(question=_cut(ev["check"], 200), unknown=_sentence(ev.get("fix")) or "Whether this is answered another way.",
                     accepts=["yes, with the file:line of what answers it", "no", "not a problem, with the reason"],
                     after="A line that answers it: checked on the next scan. No: it stays flagged with this fix.")
            out.append(c)
    elif reason in FLAGS:
        qkind, key = FLAGS[reason]
        c = _base(f, qkind, "flag")
        part = f.get(c["kind"]) if isinstance(f.get(c["kind"]), dict) else {}
        if qkind == "size":
            unit = UNITS[key]
            table = str((f.get("tables") or [""])[0]) if key == "rows" else ""
            fn = str(part.get("function") or c["symbol"])
            about = f"table:{table}" if table else (f"symbol:{c['file']}#{fn}" if c["file"] and fn else "")
            c.update(value_key=key, unit=unit, about=about,
                     question=f"How many rows does {table} hold?" if table else f"How many items does one call of {fn} loop over?",
                     unknown=("The size of the table in production." if table else "How many items the loop sees in one call."),
                     accepts=[f"a number of {unit}, with the file:line that shows it", '"no limit"'],
                     after=("Saved as a note on the table; the next scan judges this at that size." if table else
                            "Saved as a note on this function. A few items: nothing to do. Many: worth sending the calls together."))
        else:
            c.update(question="Is a timeout already set for this call by a caller or a wrapper?",
                     unknown="Whether anything above this call ends it. No timeout is set at the call itself.",
                     accepts=["yes or no, with the file:line that sets it", "not a problem, with the reason"],
                     after="Yes with a line: checked on the next scan, then no longer flagged. No: it stays flagged.")
        out.append(c)
    elif state == "blocked" and reason not in TRADE_OFF_REASONS and not (o.get("evidence") or {}).get("trade_off") and (str(f.get("severity")) in ("medium", "high", "critical") or (f.get("heat") or {}).get("level") == "hot") \
            and (o.get("from") in ("sandbox", "production") or isinstance(f.get("scan"), dict)
                 or ((f.get("proof") or {}).get("measures") if isinstance(f.get("proof"), dict) else None)):
        c = _base(f, "intended", "no_fix_yet")
        c.update(question="We measured a problem here and found no fix: is it known, or can it be changed by hand?",
                 unknown=_sentence(str(o.get("next_step") or reason).replace("_", " ")) or "A fix that keeps the result the same.",
                 accepts=["intended, with the reason", "a commit that changes it, which we check on the next scan"],
                 after="A reason: saved as a note and no longer raised. A commit: the next scan measures it again.")
        out.append(c)
    noticed = rv.get("noticed") if isinstance(rv.get("noticed"), dict) else None
    runs = ((rv.get("answers") or {}).get("runs") or {}) if isinstance(rv.get("answers"), dict) else {}
    if runs.get("answer") in ("test_or_script", "client_code", "vendored"):
        noticed = None      # read in code the review says is no server's (a demo command, a test): its answer changes nothing
    if noticed and noticed.get("note") and noticed.get("evidence"):
        file, line = _line_of(noticed["evidence"])
        c = _base(f, "noticed", "noticed")
        c.update(key=key_of(f"{f.get('id')}|{file}", "noticed"), label="N-", file=file, lines=[line], symbol="", measured="",
                 question="Something odd: " + _cut(noticed["note"], 120), saw=_sentence(noticed["note"], 300),
                 unknown="Whether that is intended.",
                 accepts=["intended, with the reason", "not intended (then: change it and tell us the commit; we check it on the next scan)"],
                 after="If you record a reason, we save it as a note on this file and stop raising it.")
        out.append(c)
    return out


def _changes_a_verdict(f: dict, answers: dict, question: str) -> bool:
    """Whether some answer to the review's open question would show the item: when every answer leaves it set aside or too
    small (another answer already decides that), the owner is not asked."""
    from . import sceptic, showgate
    problem = showgate.path_of(f) == "problem"
    for a in sceptic.ANSWERS.get(question, ()):
        if a == "unknown":
            continue
        name, _ = sceptic.verdict({**answers, question: {**(answers.get(question) or {}), "answer": a, "stated": True}},
                                  sceptic.harm_shown(f), problem_only=problem)
        if name not in ("set_aside", "too_small"):
            return True
    return False


def _raised_elsewhere(data: dict) -> list[tuple[str, int, str]]:
    """The lines another item already raises (file, line, the finding's id): the likely tier's items and the findings shown
    as a fix or a problem."""
    out = [(str(i.get("file") or ""), int(i.get("line") or 0), "") for i in ((data.get("likely") or {}).get("items") or []) if isinstance(i, dict)]
    for f in data.get("findings") or []:
        o = f.get("outcome") if isinstance(f.get("outcome"), dict) else {}
        site = f.get("site") if isinstance(f.get("site"), dict) else {}
        if o.get("state") in ("fixed", "blocked") and site.get("file"):
            out.append((str(site["file"]), int(site.get("line") or 0), str(f.get("id") or "")))
    return [r for r in out if r[0] and r[1]]


def _job_check(f: dict, ctx) -> list[dict]:
    """A scheduled job that re-reads or rewrites everything (jobwork.py); it stands for the finding's "no fix yet" check."""
    from . import jobwork
    got = jobwork.check_of(f, ctx)
    if not got:
        return []
    c = _base(f, "intended", "flag")        # the same key as the "no fix yet" check, which it replaces
    c.update({k: got[k] for k in ("question", "unknown", "accepts", "after")}, measured=_sentence(got["measured"], 600))
    file, line = _line_of(got["schedule"]["evidence"])
    if file == c["file"] and line and line not in c["lines"]:
        c["lines"].append(line)
    return [c]


def loop_findings(out_dir: Path | None, root: Path | None = None) -> list[dict]:
    """The loop patterns whose batch is a "Possible fix" (precision.is_possible: one batched read gave every item its own
    rows, how many items the loop sees is not known), as findings for the size check: the best member's outcome, the
    loop's place, and the question flagged.loop_questions asks (how many items, about the loop's file). A loop whose every
    call path caps what it loops over (a length check that refuses, a cap passed by keyword: scale/longrun.input_cap) is
    not asked about: the code answers it."""
    import json
    from . import precision
    from .expected import question_id
    if not out_dir:
        return []
    try:
        loops = json.loads((Path(out_dir) / "loops.json").read_text())
        pats = {p.get("fingerprint"): p for p in json.loads((Path(out_dir) / "patterns.json").read_text()).get("patterns") or []}
    except (OSError, ValueError):
        return []
    out = []
    state: dict = {}
    for e in loops.get("patterns") or []:
        best = max((m for m in e.get("members") or [] if precision.is_possible(m.get("outcome"))),
                   key=lambda m: float(((m["outcome"].get("evidence") or {}).get("worth") or {}).get("saved_per_item_ms") or 0), default=None)
        if best is None or not e.get("id"):
            continue
        p = pats.get(e.get("fingerprint")) or {}
        loop = (p.get("loops") or [{}])[0]
        if root is not None and loop.get("file") and loop.get("line"):
            try:
                from .kinds.scale.longrun import input_cap
                if input_cap(root, loop, state):
                    continue
            except Exception:       # noqa: BLE001 -- not read: asked, as before
                pass
        about = f"file:{loop.get('file') or best.get('file')}"
        qid = question_id("items", about)
        out.append({"id": e["id"], "kind": "loop", "severity": "medium", "write": e.get("kind") == "per_item_write",
                    "title": f"{(p.get('kind') or 'loop').replace('_', ' ')} in {loop.get('function') or best.get('symbol') or ''}".strip(),
                    "site": {"file": loop.get("file") or best.get("file"), "line": loop.get("line") or best.get("line"),
                             "symbol": loop.get("function") or ""},
                    "outcome": best["outcome"], "proof": {"sized_by": {"question": qid, "about": about}},
                    "_question": {"id": qid, "key": "items", "about": about, "default": 1000,
                                  "why_code": "when the batch's saving matters depends on how many items the loop sees, which nothing gave"}})
    return out


_ID_ONLY = re.compile(r"[A-Za-z]{1,8}[-_][0-9A-Za-z]{2,}|[0-9a-f]{6,}|[a-z]{1,8}[0-9a-f]{6,}")


def readable(question) -> bool:
    """A question someone can answer: words, not only an id (ASK-89fe, a hash) or a placeholder."""
    text = str(question or "").strip().rstrip("?").strip()
    if not text or _ID_ONLY.fullmatch(text):
        return False
    return len(re.findall(r"[A-Za-z]{2,}", text)) >= 3


def derive(data: dict, out_dir: Path | None, root: Path | None, config: dict | None = None, answered: list | None = None) -> list[dict]:
    """Every check of a findings.json document, most valuable first, at most `[checks] max_per_run`. The questions the
    code answers (ctxgate.answered) are left out and, when `answered` is a list, listed there with the fact."""
    from . import expected
    st = settings_of(config)
    if not st["enabled"]:
        return []
    questions = {q["id"]: q for q in (expected.load_questions(out_dir) if out_dir else [])}
    found: dict[str, dict] = {}
    asked: set[tuple] = set()       # one question per place: two findings at one line ask it once
    loops = loop_findings(out_dir, root)
    for f in loops:
        questions.setdefault(f["_question"]["id"], f["_question"])
    from . import ctxgate, jobwork
    job = jobwork.Context(out_dir, config, root)
    ctx = ctxgate.context_of(root, out_dir)
    from .hunt import SETTINGS as HUNT
    window = int(HUNT["site_window"])
    raised = _raised_elsewhere(data)
    for f in list(data.get("findings") or []) + loops:
        if not isinstance(f, dict) or not f.get("id"):
            continue
        for c in _job_check(f, job) + of_finding(f, questions):
            if not readable(c.get("question")):
                continue        # a question with no words of its own (an id, a placeholder) is never asked
            line = (c.get("lines") or [0])[0]
            if c.get("source") == "noticed" and any(p == c.get("file") and abs(n - line) <= window and who != f.get("id")
                                                    for p, n, who in raised):
                continue        # a remark at a line a likely issue or a shown finding already raises: asked there, not again
            # asked only about a fact the code does not state (context.py)
            try:
                fact = ctxgate.answered(ctx, c, f, root)
            except Exception:       # noqa: BLE001 -- a fact that cannot be read answers nothing: asked
                fact = None
            if fact:
                if answered is not None:
                    answered.append({"label": c["label"], "finding": c["finding"], "qkind": c["qkind"],
                                     "fact": {k: fact.get(k) for k in ("check", "value", "basis", "at", "reader", "words") if fact.get(k) is not None}})
                continue
            # a size answered once for its place (`about`) answers every check that asks it
            # a remark the reviews noticed is one question per line, however each review worded it
            same = (c.get("source"), c.get("question"), c.get("about")) if c.get("about") else \
                (c.get("source"), "" if c.get("source") == "noticed" else c.get("question"), c.get("file"), tuple((c.get("lines") or [])[:1]))
            if c["key"] in found or (c.get("file") and same in asked):
                continue
            asked.add(same)
            part =f.get(c["kind"]) if isinstance(f.get(c["kind"]), dict) else {}
            c["snippet"] = snippet(root, c["file"], c["lines"], st["snippet_lines"], part.get("code") or part.get("pattern") or "")
            c["source_words"] = SOURCES[c["source"]][0]
            found[c["key"]] = c
    out = sorted(found.values(), key=lambda c: (-c["rank"], c["label"], c["key"]))[:st["max_per_run"]]
    for key, e in _answer_notes(root, out_dir).items():
        # an answer that named a line: read here, where the file is, so the server can accept it or open the check again
        ref = str((e.get("source") or {}).get("line") or "")
        if key in found and ref:
            got, text = line_shows(root, ref, f"{e.get('title') or ''} {e.get('text') or ''}")
            found[key]["answer_check"] = {"ref": ref, "result": "found" if got == "found" else "not_found", "text": text}
    n = 0
    for c in sorted((c for c in out if c["label"] == "N-"), key=lambda c: (c["file"], c["lines"], c["key"])):
        n += 1
        c["label"] = f"N-{n:03d}"
    return out


def _answer_notes(root: Path | None, out_dir: Path | None) -> dict[str, dict]:
    """check key -> the active learning written as its answer (source.check)."""
    try:
        from . import learnings as L
        st = L.reader(root, out_dir) if root else None
        entries = st.entries() if st is not None else []
    except Exception:       # noqa: BLE001 -- a note is never worth a failed report
        return {}
    return {str(e["source"]["check"]): e for e in entries if e.get("status") == "active" and (e.get("source") or {}).get("check")}


def write(root: Path | None, out_dir: Path, data: dict, config: dict | None = None) -> list[dict]:
    answered: list = []
    checks = derive(data, out_dir, root, config, answered)
    doc = {"schema_version": 1, "checks": checks, **({"answered_by_code": answered} if answered else {})}
    (Path(out_dir) / FILE).write_text(json.dumps(doc, indent=1, ensure_ascii=False))
    return checks


def load(out_dir: Path) -> list[dict]:
    try:
        doc = json.loads((Path(out_dir) / FILE).read_text())
    except (OSError, ValueError):
        return []
    return [c for c in doc.get("checks") or [] if isinstance(c, dict) and c.get("key")]


def bundle_section(out_dir: Path) -> dict | None:
    checks = load(out_dir)
    return {"schema_version": 1, "items": checks} if checks else None


# --------------------------------------------------------------------------- the message an agent reads

def answer_line(c: dict, how: str) -> list[str]:
    """How to answer, in the caller's own form: the console tool, the local tool or the command."""
    ident = c.get("label") or c["key"]
    if how == "cli":
        head, sep = f"codecop checks answer {ident}", " --"
        args = {"size": "size ...", "evidence": 'evidence "path:line"', "yes": "yes|--no", "intended": "intended|--not-intended",
                "reason": 'reason "..."'}
    else:
        head, sep = f"{how} id={ident}", " "
        args = {"size": "size=...", "evidence": 'evidence="path:line"', "yes": "yes=true|false", "intended": "intended=true|false",
                "reason": 'reason="..."'}
    if c.get("qkind") == "size":
        tail = sep.join(["", args["size"], args["evidence"]])
    elif c.get("qkind") == "intended" or c.get("source") in ("noticed", "no_fix_yet"):
        tail = sep.join(["", args["intended"], args["reason"]])
    else:
        tail = sep.join(["", args["yes"], args["evidence"]])
    return [f"Answer:  {head}", "        " + tail]


def message(c: dict, how: str = "console_check_answer", state: str = "open", width: int = DEFAULTS["message_width"]) -> str:
    """One check as plain text, under about 25 lines."""
    def wrap(text: str) -> list[str]:
        return textwrap.wrap(text, width) or []
    where = c.get("file") or ""
    lines = [n for n in c.get("lines") or [] if n]
    out = [f"CodeCop check {c.get('label') or c['key']} ({state})",
           (f"{where}:{', '.join(str(n) for n in lines)}" if lines else where) + (f"  {c['symbol']}()" if c.get("symbol") else ""), ""]
    if c.get("source") == "noticed":
        out += ["Not a measured finding. Something looks unintended:", ""]
    else:
        out += wrap(c.get("measured") or "")[:6] + [""]
    code = [f"  {n}  {text if len(text) <= width - 8 else text[:width - 9] + '…'}" for n, text in (c.get("snippet") or [])[-4:]]
    if code:
        out += code + [""]
    if c.get("source") == "noticed":
        out += wrap(c.get("saw") or "")[:4] + [""]
    else:
        out += wrap("What we could not find: " + (c.get("unknown") or ""))[:4] + [""]
    out.append("Please check and answer one of:")
    for a in c.get("accepts") or []:
        w = textwrap.wrap(a, width - 4)
        out += [f"  - {w[0]}"] + [f"    {x}" for x in w[1:]] if w else []
    out += [""] + answer_line(c, how) + [""] + wrap(c.get("after") or "")[:3]
    return "\n".join(out).rstrip()


def for_files(checks: list[dict], files: list[str] | None) -> list[dict]:
    """The checks on these paths (a file, or a directory prefix); all of them when none is named."""
    wanted = [str(f).strip().lstrip("./") for f in files or [] if str(f).strip()]
    if not wanted:
        return checks
    return [c for c in checks if any(c.get("file") == w or c.get("file", "").startswith(w.rstrip("/") + "/") for w in wanted)]


# --------------------------------------------------------------------------- answers kept here (no server)

def parse_size(text: Any) -> float | None:
    """A size as typed: 20000, 20k, 16 KB, 2.4M (None when it is not one)."""
    m = re.fullmatch(r"\s*([0-9][0-9_,]*(?:\.[0-9]+)?)\s*([kmg])?(?:i?b|b)?\s*[a-z ]*", str(text if text is not None else "").lower())
    if not m:
        return None
    n = float(m.group(1).replace(",", "").replace("_", "")) * {"k": 1_000, "m": 1_000_000, "g": 1_000_000_000}.get(m.group(2) or "", 1)
    return n if 0 <= n < 1e15 else None


def load_answers(out_dir: Path) -> dict:
    try:
        doc = json.loads((Path(out_dir) / ANSWERS_FILE).read_text())
    except (OSError, ValueError):
        return {}
    return doc.get("checks") if isinstance(doc.get("checks"), dict) else {}


def find(checks: list[dict], ident: str) -> dict | None:
    ident = str(ident or "").strip()
    return next((c for c in checks if ident in (c["key"], c.get("label"))), None)


def line_shows(root: Path | None, ref: str, text: str) -> tuple[str, str]:
    """('found' | 'not_found' | 'no_line', the line's text): whether `path:line` exists and holds a name the answer gives."""
    from .heat import cited
    file, line = _line_of(ref)
    if not cited(root, ref):
        return "no_line", ""
    src = (Path(root) / file).read_text(errors="replace").splitlines()
    near = src[max(0, line - 2):line + 1]
    # the names of code the answer gives (page_size, MAX_BODY, withTimeout); plain words are not names
    names = {t for t in re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", text or "")
             if "_" in t or (t.isupper() and len(t) >= 3) or re.search(r"[a-z][A-Z]", t)}
    hit = next((s for s in near if any(n in s for n in names)), None)
    if names and hit is None:
        return "not_found", src[line - 1].strip()[:200]
    return "found", (hit or src[line - 1]).strip()[:200]


def state_of(c: dict, answers: dict) -> str:
    a = answers.get(c["key"])
    return a.get("state", "answered") if isinstance(a, dict) else "open"


def answer(root: Path, out_dir: Path, ident: str, *, by: str, person: bool, size: Any = None, no_limit: bool = False, yes: bool | None = None,
           intended: bool | None = None, not_a_problem: bool = False, reason: str = "", evidence: str = "", commit: str = "") -> tuple[dict, str]:
    """One answer to a local check: kept in check_answers.json, and as a learning when it is a size or a reason. A line
    reference is checked against the code at once. Returns (the record, what was done in one line). Raises ValueError."""
    from . import learnings as L
    checks = load(out_dir)
    c = find(checks, ident)
    if c is None:
        raise ValueError(f"no check {ident}: `codecop checks` lists them")
    basis = "user" if person else "claimed"
    rec: dict = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "by": by, "who": "person" if person else "agent",
                 "evidence": evidence, "state": "answered"}
    said, note = "", None
    shown = ""
    if evidence:
        got, text = line_shows(root, evidence, " ".join(x for x in (reason, str(size or "")) if x))
        if got == "no_line":
            raise ValueError(f"{evidence} is not a line of this repository")
        if got != "found":
            raise ValueError(f"{evidence} does not show it: `{text}`. Not saved: name the line that does.")
        rec["evidence_check"] = got
        shown = f" {evidence} checked: `{text}`."
    st = L.Store(root, out_dir)
    from . import statedir
    if Path(out_dir).resolve() == statedir.out_dir(root, migrate=False).resolve():
        L.asked(st)     # the answer was asked for: kept with the repository's notes, as with an in-repository out dir
    src = {"check": c["key"], **({"ask": c["ask"]} if c.get("ask") else {}), **({"line": evidence} if evidence else {}),
           **({"commit": commit} if re.fullmatch(r"[0-9a-f]{7,40}", commit or "") else {})}
    if size is not None or no_limit:
        if c.get("qkind") != "size":
            raise ValueError("this check does not ask for a size")
        n = c.get("default") if no_limit else parse_size(size)
        if n is None:
            raise ValueError("give the size as a number: 20000, 20k, 16 KB")
        rec.update(answer="no_limit" if no_limit else "size", value=int(n), unit=c.get("unit") or "")
        said = "No limit." if no_limit else f"{int(n):,} {c.get('unit') or ''}".strip() + "."
        if c.get("value_key"):
            about = L.parse_about([c["about"]]) if c.get("about") else []
            same = [e for e in st.entries() if e["kind"] == "expect" and e["status"] != "retired" and e["about"] == about
                    and L.value_key(e.get("value")) == c["value_key"]]
            value = {c["value_key"]: int(n), "max": int(n)}
            text = f"{L.VALUE_WORDS[c['value_key']].capitalize()}: {int(n):,}, the answer to check {c['label']}" + (f": {reason}" if reason else ".")
            note = (st.revise(same[0]["id"], by=by, why=f"check {c['label']}", text=text, value=value, basis=basis) if same else
                    st.add(kind="expect", about=about, text=text, value=value, basis=basis, by=by, source=src)[0])
    elif intended is True or not_a_problem:
        if not reason.strip():
            raise ValueError("say why: a reason is what is saved")
        rec.update(answer="not_a_problem" if not_a_problem else "intended", reason=reason, state="settled")
        said = ("Not a problem: " if not_a_problem else "Intended: ") + _sentence(reason)
        note = st.add(kind="decision", about=[f"file:{c['file']}"] if c.get("file") else [], title=_cut(said, 80), text=said,
                      basis=basis, by=by, source=src)[0]
    elif intended is False or commit:
        rec.update(answer="fixed" if commit else "not_intended", commit=commit, reason=reason)
        said = (f"Changed in commit {commit[:12]}." if commit else "Not intended.") + (f" {_sentence(reason)}" if reason else "")
    elif yes is not None and c.get("qkind") == "scope" and isinstance(c.get("proposal"), dict):
        # the owner's tenancy rule: kept as a decision whose value the next scan acts on (shapes/tenancy.py)
        p = c["proposal"]
        aside = sorted({w for ws in (p.get("aside") or {}).values() for w in ws})
        value = {"tenancy": {"column": p.get("column"), "must": bool(yes), "tables": list(p.get("tables") or []),
                             "optional": list(p.get("optional") or []), "aside": aside}}
        n = len(value["tenancy"]["tables"])
        text = (f"Every statement on {n} table{'s' if n != 1 else ''} filters by {p.get('column')}; {len(aside)} functions may read "
                f"across accounts (the answer to check {c['label']})" if yes else
                f"These {n} tables are not split by {p.get('column')} (the answer to check {c['label']})") + (f": {reason}" if reason else ".")
        title = f"Tenancy rule: {p.get('column')}" if yes else f"Not split by {p.get('column')}"
        rec.update(answer="yes" if yes else "no", reason=reason, state="settled")
        said = ("Yes: the rule is kept." if yes else "No: not asked again.") + (f" {_sentence(reason)}" if reason else "")
        same = [e for e in st.entries() if e["status"] == "active" and (L.clean_rule(e.get("value")) or {}).get("tenancy", {}).get("column") == p.get("column")]
        about = [f"table:{t}" for t in value["tenancy"]["tables"][:L.MAX_ABOUT]]
        note = (st.revise(same[0]["id"], by=by, why=f"check {c['label']}", text=text, value=value, title=title, basis=basis) if same else
                st.add(kind="decision", about=about, title=title, text=text, value=value, basis=basis, by=by, source=src)[0])
    elif yes is not None:
        rec.update(answer="yes" if yes else "no", reason=reason)
        said = ("Yes." if yes else "No.") + (f" {_sentence(reason)}" if reason else "")
    else:
        raise ValueError("give an answer: a size, yes or no, intended or not, or not a problem with the reason")
    rec["text"] = said
    if note:
        rec["learning"] = note["id"]
    answers = load_answers(out_dir)
    prev = answers.get(c["key"]) if isinstance(answers.get(c["key"]), dict) else {}
    rec["entries"] = list(prev.get("entries") or []) + [{k: rec[k] for k in ("who", "by", "text", "evidence", "at")}]
    answers[c["key"]] = rec
    (Path(out_dir) / ANSWERS_FILE).write_text(json.dumps({"schema_version": 1, "checks": answers}, indent=1, ensure_ascii=False))
    after = {"size": "The next scan measures at this size." if c.get("ask") else "Saved as a note.", "no_limit": "The next scan measures at the assumed size.",
             "intended": "Saved as a note; no longer raised.", "not_a_problem": "Saved as a note; no longer raised.",
             "fixed": "The next scan checks it.", "not_intended": "Tell us the commit when it is changed.",
             "yes": "The next scan checks it.", "no": "It stays as it is."}[rec["answer"]]
    if c.get("qkind") == "scope":
        after = ("The next scan measures what breaks it with two accounts." if rec["answer"] == "yes" else "Saved as a note; no longer asked.")
    return rec, f"{c['label']}: {said}{shown} {after}" + (f" Note {note['id']} [{basis}]." if note else "")


def listing(out_dir: Path, files: list[str] | None = None, how: str = "check_answer", limit: int | None = None, every: bool = False) -> str:
    """The open checks for these files as the messages an agent reads, most valuable first."""
    checks, answers = load(out_dir), load_answers(out_dir)
    mine = for_files(checks, files)
    shown = [c for c in mine if every or state_of(c, answers) == "open"]
    if not shown:
        return ("No open checks" + (" for these files" if files else "") + f" ({len(checks)} in the last scan)."
                if checks else "No checks in the last scan's out dir.")
    part = shown[:limit] if limit else shown
    head = f"{len(shown)} check{'s' if len(shown) != 1 else ''}" + (f", the first {len(part)}" if len(part) < len(shown) else "") + ":"
    return head + "\n\n" + "\n\n---\n\n".join(message(c, how, state_of(c, answers)) for c in part)


# --------------------------------------------------------------------------- `codecop mcp`

MCP_TOOLS = [
    {"name": "checks",
     "description": "What the last scan could not settle and asks you to confirm: a size nobody stated, a yes or no the code "
                    "answers, something that looks unintended. Call it with the `files` you are about to edit, and again when "
                    "you finish. Each check says where to look, what was measured, what is not known and how to answer.",
     "inputSchema": {"type": "object", "properties": {
         "files": {"type": "array", "items": {"type": "string"}, "description": "Paths (files or directories) you are working on."},
         "limit": {"type": "integer", "minimum": 1}, "all": {"type": "boolean", "description": "Also the answered ones."}},
         "additionalProperties": False},
     "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}},
    {"name": "check_answer",
     "description": "Answer one check (`id` from `checks`) with what you can verify in the code: `size` (a number, with its "
                    "unit as the check asks), `no_limit`, `yes`, `intended` or `not_a_problem` with a `reason`; `evidence` "
                    "path:line that shows it; `commit` when you changed it. A line reference is checked at once; a size is "
                    "measured by the next scan; a reason is saved as claimed.",
     "inputSchema": {"type": "object", "properties": {
         "id": {"type": "string"}, "size": {"type": ["number", "string"]}, "no_limit": {"type": "boolean"}, "yes": {"type": "boolean"},
         "intended": {"type": "boolean"}, "not_a_problem": {"type": "boolean"}, "reason": {"type": "string"},
         "evidence": {"type": "string", "description": "path:line"}, "commit": {"type": "string"}},
         "required": ["id"], "additionalProperties": False},
     "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}},
]
MCP_NAMES = tuple(t["name"] for t in MCP_TOOLS)


def mcp_call(stage, name: str, args: dict, client: str) -> str:
    from . import learnings as L
    if name == "checks":
        return listing(stage.out, args.get("files"), "check_answer", args.get("limit") or 5, bool(args.get("all")))
    root = stage.learn_root or stage.repo
    by = "agent:" + (L.clean_label(client) or "unknown") + "@" + L.user_label(root).split(":", 1)[1]
    _, text = answer(root, stage.out, str(args.get("id") or ""), by=by, person=False,
                     **{k: args[k] for k in ("size", "no_limit", "yes", "intended", "not_a_problem", "reason", "evidence", "commit")
                        if args.get(k) is not None})
    return text
