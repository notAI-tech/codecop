"""The proof list as the local MCP tools `what_to_prove` and `prove` call it (mcptools.py): a thin adapter over proofs/.

    what_to_prove(repo, out, ref="", pr_number=None) -> {checks: [row], questions: {rows: [row], ...}, counts, coverage, ...}
    prove(repo, out, item=..., state="", file="", skip="", by="", found="", because="", answer=None) -> row

A row: {id, kind, where, what, must_show, words, optional?, proof}. `words` is one of the row words people read
(rules.ROW_WORDS); `optional`: it cannot fail the pull-request check and nothing is recorded for it. A refusal raises
ValueError with a readable message. `ref`: a commit instead of the working tree; it must be the commit checked out. A
pull request number is a hosted matter and is refused here.
"""

from __future__ import annotations

import json
from pathlib import Path

from .proofs import rules


def row(it: dict, extra: dict | None = None) -> dict:
    keep = ("state", "words", "result", "reason", "why", "by", "recorded")
    states = [{k: p.get(k) for k in keep if p.get(k) not in (None, "", {}) and not (k == "why" and p.get(k) == rules.NOT_REQUIRED)}
              for p in it.get("proof") or []]
    out = {"id": it["id"], "kind": it["kind"], "where": it["where"], "what": it["what"], "must_show": list(it["must_show"]),
           "words": it["words"], **({"optional": True} if it.get("optional") else {})}
    if any(p["status"] != "missing" for p in it.get("proof") or []) or extra:
        out["proof"] = {"states": states, **(extra or {})}
    res = rules.result_of(it)
    if res:
        out["result"] = res
    if it.get("confirmed"):     # the agent confirmed a problem and did not fix it: fix it, or the user approves leaving it
        out["confirmed"] = {k: it["confirmed"].get(k) for k in ("state", "because") if it["confirmed"].get(k)}
    if it.get("said"):      # what the agent said checking it led to ("Agent says"), never proof
        out["agent_says"] = [{k: x[k] for k in ("state", "found", "because", "words", "flag") if x.get(k) not in (None, "")} for x in it["said"]]
    calls = (it.get("detail") or {}).get("calls")
    if calls:
        out["calls"] = list(calls)
    if it["kind"] == "check":       # a question: its form, why, cost and who wrote the words
        d = it.get("detail") or {}
        p = (it.get("proof") or [{}])[0]
        case = d.get("case") or {}
        out.update(check=rules.CASE_LABELS.get(case.get("case_kind") or "", "") or rules.CHECK_WORDS.get(it.get("check") or "", ""),
                   why=d.get("sharp_why") or d.get("why") or "", cost=d.get("cost") or "",
                   **({"input": case["input"]} if case.get("input") else {}), **({"does": case["does"]} if case.get("does") else {}),
                   **({"should": case["should"]} if case.get("should") else {}),
                   answer_form=dict(d.get("form") or {}), source=d.get("source") or "", answer_with=answer_with(it),
                   **({"required": True} if it.get("required") else {}))
        ans = (p.get("evidence") or {}).get("answer")
        if ans:
            out["answer"] = ans
    elif it["kind"] == "query" and rules.FIGURES_STATE in it["must_show"]:
        spec = (it.get("detail") or {}).get("limit") or {}
        if not spec.get("nothing"):
            out["answer_with"] = answer_with(it)
        if spec:
            from .proofs import limits
            out["limit"] = limits.spec_line(spec)
    if (it.get("detail") or {}).get("load"):
        out["load"] = it["detail"]["load"]
    if it.get("figures"):
        f = it["figures"]
        out["timings"] = {**f["figures"], "line": rules.figures_words(f["figures"], f.get("cross"), f.get("limit"), (it.get("detail") or {}).get("limit"),
                                                                      f.get("by") or "agent", f.get("notes")),
                          "flags": list((f.get("cross") or {}).get("flags") or []), **({"limit": f["limit"]} if f.get("limit") else {})}
    return out


def answer_with(it: dict) -> str:
    """One prove call that answers this question (or this query row's timings), its form's fields as placeholders."""
    return rules.answer_call(it["id"], it["kind"], (it.get("detail") or {}).get("form"), (it.get("detail") or {}).get("limit"))


HOW = ("Do one of three things with each row. Answer it: a check or a new query, prove {item} first (CodeCop runs it; a new "
       "query at three sizes in its sandbox); a question, or a new query's sizes where CodeCop says it cannot run them (it "
       "computes the limit from yours), its answer_with call filled in, run where you can, never an invented number. Where you only read the code: "
       "prove {item, answer: {ran: \"no\", at: \"<file:line you read>\"}, found, because} (a question: its own form says "
       "where). Skip it: prove {item, skip: \"<why>\"}. Or record your user's approval: prove {item, approved: \"<their "
       "reason>\", user_confirmed: true}, only after they said yes. If a row shows a real problem in your change, fix it, then "
       "answer found: fixed; to leave one, ask your user first.")


def what_to_prove(repo: Path, out: Path | None = None, *, ref: str = "", pr_number: int | None = None, all: bool = False) -> dict:  # noqa: A002
    from . import proofs
    from .proofs.change import ChangeError
    if pr_number is not None:
        raise ValueError("a pull request's proof list is read on the server; here the list is of the checkout: leave pr_number out")
    try:
        doc = proofs.what_to_prove(Path(repo), None, ref or None, all)
    except ChangeError as e:
        raise ValueError(str(e)) from e
    from . import history
    paths = [f["path"] for f in doc.get("change", {}).get("files", []) if f.get("path")]
    places = {f["path"]: f["lines"] for f in doc["change"]["files"] if f.get("lines")}
    cases = history.regression_cases(Path(repo), out, paths, places=places)
    from .archmap import behavior
    cue = behavior.guidance(Path(repo), doc)
    cov = doc["coverage"]
    meta = doc.get("check_again") or {}
    checks = [row(it) for it in doc["items"] if it["kind"] != "check"]
    questions = [row(it) for it in doc["items"] if it["kind"] == "check"]
    return {**({"behavior_guidance": cue} if cue else {}),
            **({"review_incomplete": True} if meta.get("review_incomplete") else {}),
            **({"regression_cases": cases} if cases else {}), "how_to_answer": HOW if checks or questions else "", "checks": checks,
            "questions": {"rows": questions, "asked": len(questions), "possible": meta.get("of", 0), "picked": meta.get("words") or "",
                          "required": [rules.REQUIRED_LABELS[k] for k in meta.get("required") or [] if k in rules.REQUIRED_LABELS]},
            "counts": {**{k: cov["proof"][k] for k in ("of", "done", "approved", "open", "optional")}, "line": rules.count_line(cov["proof"]),
                       "agent": rules.agent_line(cov.get("agent") or {}), "strip": doc["strip"]["line"], "sentence": doc["strip"]["sentence"]},
            "coverage": cov["line"], "notes": cov["notes"], "also_worth_a_look": doc.get("hints") or [], "own": doc.get("own") or [],
            "review_suggestions": doc.get("review_suggestions") or [],
            "could_be_smaller": [{k: h[k] for k in ("id", "kind", "file", "line", "end", "name", "what", "do", "lines", "size", "other") if k in h} for h in (doc.get("smaller") or {}).get("hints") or []],
            **({"could_be_smaller_count": (doc.get("smaller") or {})["count_line"]} if (doc.get("smaller") or {}).get("count_line") else {}),
            "change": {k: doc["change"][k] for k in ("base_ref", "base", "head", "commit", "dirty")}, **({"said": doc["said"]} if doc.get("said") else {}),
            "expected": {k: v for k, v in (doc.get("expected") or {}).items() if k != "missing"}
            | {"missing": [{k: m[k] for k in ("kind", "name", "where", "ask", "read", "line")} for m in (doc.get("expected") or {}).get("missing") or []]}}


def prove(repo: Path, out: Path | None = None, *, item: str, state: str = "", file: str = "", skip: str = "", by: str = "",
          approved: str = "", user_confirmed: bool = False, found: str = "", because: str = "", answer: dict | None = None) -> dict:
    from . import proofs
    from .proofs.change import ChangeError
    try:
        got = proofs.prove(Path(repo), item, state or None, file or None, skip or None, by="person" if by == "person" else "agent",
                           approved=approved or None, user_confirmed=user_confirmed is True, found=found or None, because=because or None,
                           answer=answer)
    except ChangeError as e:
        raise ValueError(str(e)) from e
    return row(got["item"], {"answer": got["answer"], **({"cannot": got["cannot"]} if got["cannot"] else {}), **({"client": by} if by else {})})
