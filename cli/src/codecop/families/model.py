"""The statement family of a call site: what a statement is when one site sends many.

A literal query is one statement. A site whose SQL is built at run time (conditional fragments, a table or column from
a variable, a list built in a loop, text assembled across functions, a builder) has a *family*: the template with its
run-time parts, and the variants it sends, each with the condition that selects it, the basis its text came from, how
often production ran it, whether it plans, and its outcome.

    site      {id, file, line, symbol, mechanism, kind: site|builder}
    template  text with «parts», each part {expr, role: value|table|predicate|list|cte|column|order|tail|unknown}
    variants  [{id, sql, condition, basis, bases, exact, production, valid, params, outcome, unverified}]
    unbuilt   [{condition, reason}]            # shown and counted, never hidden
    coverage  {variants, judged, share_of_runs_judged, rule}
    rollup    {state, reason, next_step, verified, spread}

Sources are merged on the normalised text (realdb.match.shape: binds and literals as `?`, case and spacing removed):
two sources that give the same statement are one variant that keeps the strongest basis and lists every basis that
agreed. Two rules about weak bases hold everywhere:

- a variant with a part left out can only ever say "nothing to gain": a win measured on it is not a fix;
- a win on a statement written by the agent stays "unverified" until a stronger basis gives the same text.

Pure data: no I/O, no sandbox, no agent. Outcomes are the verdicts' own (`blockers.outcome`), unchanged.
"""

from __future__ import annotations

import hashlib
import re

from ..realdb.match import shape

SCHEMA_VERSION = 1

# Basis vocabulary, strongest first. The key is what files store; the label is what people read.
BASES = ("production", "code", "evaluated", "library", "tests", "translated", "filled", "part_left_out", "agent")
BASIS_LABEL = {
    "production": "seen in production",
    "code": "in the code",
    "evaluated": "builder evaluated",
    "library": "rendered by the library",
    "tests": "captured from tests",
    "translated": "translated ORM call",
    "filled": "filled from code",
    "part_left_out": "part left out",
    "agent": "written by the agent",
}
BASIS_HELP = {
    "production": "text from the query log, placed by text, tag or fragments",
    "code": "literal, constant, file",
    "evaluated": "a pure slice or driver ran in isolation",
    "library": "opt-in",
    "tests": "opt-in",
    "translated": "translated by rule",
    "filled": "every run-time part resolved statically",
    "part_left_out": "a predicate or tail could not be resolved; baseline only, never a fix",
    "agent": "plans, not confirmed by execution or production",
}
# Solid: a statement something executed or stored. Dashed: text somebody (a rule, the filler, the agent) wrote.
SOLID = ("production", "code", "evaluated", "library", "tests")
RANK = {b: i for i, b in enumerate(BASES)}

# Roles of a run-time part (holes.role): what the SQL around it says it stands for.
ROLES = ("value", "table", "predicate", "list", "cte", "column", "order", "tail", "unknown")

# Outcome states (blockers.STATES) and what the family roll-up shows.
JUDGED = ("fixed", "blocked", "nothing_to_gain")
ROLLUP_STATES = ("improved", "needs_another_fix", "nothing_to_gain", "could_not_be_judged")
STATE_LABEL = {"improved": "improved", "needs_another_fix": "needs another fix", "nothing_to_gain": "nothing to gain",
               "could_not_be_judged": "could not be judged"}
# Reasons a family leaves its site unjudged, in the report's wording, each with one next step (blockers.NEXT_STEP style).
REASONS = {
    "run_time_parts": "ask_agent_for_driver_or_allow_builder_evaluation",
    "variants_not_covered": "longer_window_or_allow_builder_evaluation",
    "does_not_plan": "pull_the_tables_or_check_the_statement",
    "no_statement_text": "add_query_tag_helper",
    "family_not_benchmarked": "run_baseline_pass",
}
REASON_LABEL = {
    "run_time_parts": "Run-time parts not resolved",
    "variants_not_covered": "Baseline ran, variants not covered",
    "does_not_plan": "No variant plans against the schema",
    "no_statement_text": "No statement text",
    "family_not_benchmarked": "Variants not benchmarked yet",
}
NEXT_STEP_LABEL = {
    "ask_agent_for_driver_or_allow_builder_evaluation": "ask the agent for a driver by heat, or allow builder evaluation",
    "longer_window_or_allow_builder_evaluation": "longer production window, or allow builder evaluation",
    "pull_the_tables_or_check_the_statement": "pull the database that holds the tables",
    "add_query_tag_helper": "tag the query at its client helper (codecop families tag-patch)",
    "run_baseline_pass": "run the baseline pass",
}

DEFAULTS = {
    "share_of_runs_judged": 0.8,     # a site production saw is judged when the variants with an outcome cover this share of its runs
    "max_variants": 64,              # variants kept per site; the rest are counted in `unbuilt` with reason `over_cap`
}


def normalised(sql: str) -> str:
    return shape(sql or "")


def variant_id(sql: str) -> str:
    """Hash of the normalised text: the same statement from two sources has one id."""
    return hashlib.sha1(normalised(sql).encode("utf-8", "replace")).hexdigest()[:12]


def stronger(a: str, b: str) -> str:
    return a if RANK.get(a, 99) <= RANK.get(b, 99) else b


def variant(sql: str, basis: str, *, condition: str = "", exact: bool | None = None, source: str = "",
            production: dict | None = None, notes: list[str] | None = None) -> dict:
    """One variant from one source. `exact` defaults to False for `part_left_out`, True otherwise."""
    if basis not in RANK:
        raise ValueError(f"unknown basis {basis!r}")
    if exact is None:
        exact = basis != "part_left_out"
    out = {"id": variant_id(sql), "sql": sql, "condition": condition or "", "basis": basis, "bases": [basis],
           "exact": bool(exact), "sources": [source] if source else [], "valid": None, "params": None, "outcome": None}
    if production:
        out["production"] = dict(production)
    if notes:
        out["notes"] = list(notes)[:12]
    out["unverified"] = basis == "agent"
    return out


def merge(variants: list[dict], new: dict) -> dict:
    """Add `new` to `variants` (in place): the same normalised text becomes one variant with the strongest basis.
    Returns the variant that now holds the statement."""
    for v in variants:
        if v["id"] != new["id"]:
            continue
        best = stronger(v["basis"], new["basis"])
        if best != v["basis"]:
            # the stronger source's text and condition win; the weaker one is remembered in `bases`
            v["sql"] = new["sql"]
            if new.get("condition"):
                v["condition"] = new["condition"]
        elif not v.get("condition") and new.get("condition"):
            v["condition"] = new["condition"]
        v["basis"] = best
        v["bases"] = sorted(set(v.get("bases") or []) | set(new.get("bases") or [new["basis"]]), key=lambda b: RANK[b])
        v["exact"] = bool(v.get("exact")) or bool(new.get("exact"))
        v["sources"] = list(dict.fromkeys((v.get("sources") or []) + (new.get("sources") or [])))
        if new.get("production"):
            v["production"] = _add_production(v.get("production"), new["production"])
        if new.get("notes") and not v.get("notes"):
            v["notes"] = new["notes"]
        # a win on the agent's text is verified once any stronger basis gave the same text
        v["unverified"] = all(b == "agent" for b in v["bases"])
        return v
    variants.append(new)
    return new


def _add_production(a: dict | None, b: dict) -> dict:
    if not a:
        return dict(b)
    out = dict(a)
    out["hashes"] = list(dict.fromkeys((a.get("hashes") or []) + (b.get("hashes") or [])))
    for k in ("executions", "read_bytes"):
        out[k] = int(a.get(k) or 0) + int(b.get(k) or 0) if set(a.get("hashes") or []) != set(b.get("hashes") or []) \
            else max(int(a.get(k) or 0), int(b.get(k) or 0))
    out["how"] = a.get("how") or b.get("how")
    return out


def order(variants: list[dict]) -> list[dict]:
    """Most-run first, then by basis strength, then exact before approximate; the first is the base variant."""
    return sorted(variants, key=lambda v: (-int((v.get("production") or {}).get("executions") or 0), RANK[v["basis"]],
                                           not v.get("exact"), len(v.get("sql") or "")))


def family(site: dict, *, mechanism: str = "", template: str | None = None, parts: list[dict] | None = None,
           kind: str = "site") -> dict:
    return {
        "site": {"id": site.get("id", ""), "file": site.get("file", ""), "line": site.get("line", 0), "symbol": site.get("symbol", ""),
                 "engine": site.get("engine", ""), "language": site.get("language", ""), "mechanism": mechanism, "kind": kind},
        "template": {"text": site.get("sql") if template is None else template, "parts": parts or []},
        "variants": [], "unbuilt": [], "coverage": None, "rollup": None,
    }


def add_unbuilt(fam: dict, condition: str, reason: str, detail: str = "") -> None:
    row = {"condition": condition, "reason": reason}
    if detail:
        row["detail"] = detail[:300]
    if row not in fam["unbuilt"]:
        fam["unbuilt"].append(row)


def share_of_site(fam: dict) -> None:
    """Each variant's share of the site's observed runs."""
    total = sum(int((v.get("production") or {}).get("executions") or 0) for v in fam["variants"])
    for v in fam["variants"]:
        p = v.get("production")
        if p:
            p["share_of_site"] = round(int(p.get("executions") or 0) / total, 4) if total else 0.0


def _tables(sql: str) -> frozenset[str]:
    from ..realdb.match import tables_in
    return frozenset(tables_in(normalised(sql)))


def effective_state(v: dict) -> str | None:
    """The state a variant's outcome contributes to its site, after the weak-basis rules. None: no outcome."""
    o = v.get("outcome") or {}
    st = o.get("state")
    if st not in JUDGED:
        return None
    if v.get("basis") == "part_left_out" or not v.get("exact", True):
        # a statement with a part left out is fit for a baseline only: its fix or "needs another fix" is not one
        return "nothing_to_gain" if st == "nothing_to_gain" else None
    return st


def rollup(fam: dict, settings: dict | None = None) -> dict:
    """The site's state from its variants. Sets fam['coverage'] and
    fam['rollup'] and returns the roll-up."""
    cfg = {**DEFAULTS, **(settings or {})}
    vs = fam["variants"]
    share_of_site(fam)
    judged = [v for v in vs if effective_state(v)]
    runs = sum(int((v.get("production") or {}).get("executions") or 0) for v in vs)
    runs_judged = sum(int((v.get("production") or {}).get("executions") or 0) for v in judged)
    if runs:
        share = runs_judged / runs
        covered = share >= float(cfg["share_of_runs_judged"])
        rule = f"variants with an outcome cover {share:.0%} of the site's runs (need {float(cfg['share_of_runs_judged']):.0%})"
    else:
        share = None
        base = vs[0] if vs else None
        base_tables = _tables(base["sql"]) if base else frozenset()
        needed = [v for v in vs if v is base or _tables(v["sql"]) != base_tables]
        covered = bool(vs) and all(effective_state(v) for v in needed)
        rule = "not seen in production: the base variant and every variant that changes the table set need an outcome"
    fam["coverage"] = {"variants": len(vs), "judged": len(judged), "unbuilt": len(fam["unbuilt"]),
                       "share_of_runs_judged": round(share, 4) if share is not None else None, "covered": covered, "rule": rule}
    states = {v["id"]: effective_state(v) for v in vs}
    fixed = [v for v in vs if states[v["id"]] == "fixed"]
    regress = [v for v in vs if (v.get("outcome") or {}).get("evidence", {}).get("regressed_by_fix")]
    if fixed and covered and not regress:
        verified = [v for v in fixed if not v.get("unverified")]
        out = {"state": "improved", "verified": bool(verified)}
    elif covered and any(states[v["id"]] == "blocked" for v in vs):
        out = {"state": "needs_another_fix"}
    elif covered and judged and all(states[v["id"]] in ("nothing_to_gain", None) for v in judged):
        out = {"state": "nothing_to_gain"}
    else:
        out = {"state": "could_not_be_judged", "reason": unjudged_reason(fam, judged, share)}
        out["next_step"] = REASONS[out["reason"]]
    out["spread"] = spread(fam, fixed, runs)
    fam["rollup"] = out
    return out


def unjudged_reason(fam: dict, judged: list[dict], share: float | None) -> str:
    vs = fam["variants"]
    if not vs:
        if not (fam["template"].get("text") or "").strip():
            return "no_statement_text"
        return "run_time_parts"
    if all((v.get("valid") or {}).get("planned") is False for v in vs):
        return "does_not_plan"
    if judged:
        return "variants_not_covered"
    return "family_not_benchmarked"


def spread(fam: dict, fixed: list[dict], runs: int) -> str:
    """The line under the chip: 'fix helps 3 of 8 variants, 71% of runs'."""
    n = len(fam["variants"])
    if not fixed or not n:
        return ""
    share = sum(int((v.get("production") or {}).get("executions") or 0) for v in fixed) / runs if runs else None
    return f"fix helps {len(fixed)} of {n} variants" + (f", {share:.0%} of runs" if share is not None else "")


def has_statement(fam: dict) -> bool:
    """At least one complete statement (any basis)."""
    return bool(fam["variants"])


def valid_variants(fam: dict) -> list[dict]:
    return [v for v in fam["variants"] if (v.get("valid") or {}).get("planned")]


PLACEHOLDER = re.compile(r"«([^»]*)»")


def template_parts(text: str | None) -> list[dict]:
    """The «parts» of a template, with their roles (holes.role)."""
    from .holes import role
    out = []
    for m in PLACEHOLDER.finditer(text or ""):
        out.append({"expr": m.group(1)[:200], "role": role(text[max(0, m.start() - 200):m.start()], text[m.end():m.end() + 80]),
                    "at": m.start()})
    return out
