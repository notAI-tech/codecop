"""Kinds of finding: the shared contract and the registry that lets CodeCop carry findings that are not SQL queries.

A finding has a `kind` (`query`: today's, the default when absent; `regex`; `transaction`; room for more), a `harm`
(`speed`, `correctness`: a wrong result, measured, such as a lost update, a duplicate or a read the client cuts at its row
cap, or `both`) and
a `proof`: one unit that says how it was verified, the same shape for every kind (`proof()` below; docs/kinds.md is the
contract). The four outcome states are shared (fixed, blocked shown as "Problem found, no fix yet", not_judged, nothing_to_gain);
a kind's own reason codes carry its name as a prefix (`regex.input_bounded`), and the generic codes in `GENERIC_REASONS`
need none.

A kind is a `Kind` subclass registered with `@register`. Its hooks, each optional:

    discover(ctx)            raw call sites ({file, line, language, symbol?, ...}); discovery adds role, origins, loops
    rules(ctx, sites)        candidates ({id, file, line, ..., ask: bool}): cheap, no agent, no sandbox
    questions(ctx, cands)    budget items (ctx.item(...)) for what rules cannot judge: one run budget, one queue
    ask(ctx, cands, runner)  the paid call for the chosen candidates; answers go to ctx.verdicts (per item)
    verify(ctx, cands)       findings (finding(...)) with their proof and outcome: the sandbox verifier
    coverage(ctx, sites)     what it did not look at, as counts ({line, ...}): shown after the kind's counts
    report_html(ctx, found)  an extra section of report.html; handoff(finding) the hand-off text (default: generic)

`pipeline.py` runs them; `testkind.py` is the built-in kind used only by tests (hidden: never on unless asked for).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
QUERY = "query"
# kinds that read a pull request's change themselves (their own files or elements): a --changed-since scan does not narrow
# their sites (changed.kind_scope); every other kind judges only the sites the change can reach
OWN_CHANGE_SCOPE = ("ui", "migration", "listed", "smaller")
# the documented kinds (docs/kinds.md): reserved names
PLANNED = ("query", "regex", "transaction", "calls", "dbshape", "dbconn", "loop", "setup", "vector", "migration", "llm")
NAME = re.compile(r"^[a-z][a-z0-9_]{1,23}$")
STATES = ("fixed", "blocked", "not_judged", "nothing_to_gain")
HARMS = ("speed", "correctness", "both", "cost")
# where a proof's numbers come from: the sandbox measured them, production measured them, or someone claimed them
SOURCES = ("sandbox", "production", "claimed")
BETTER = ("lower", "higher")
# The sameness check, by kind: each kind names its own (a new kind adds its name here and to the server's words).
SAMENESS = {"query": "same_rows", "regex": "same_matches", "transaction": "same_final_state", "calls": "same_output",
            "testkind": "same_output", "dbshape": "same_rows", "dbconn": "same_output", "loop": "same_output", "setup": "same_output", "rls": "same_rows",
            "vector": "same_output", "migration": "same_schema", "scale": "same_rows",
            "llm": "same_output"}
# How a proof ran (docs/kinds.md "proof levels"): replay = CodeCop's own harness calls the library on generated inputs (no
# line of the repository runs); snippet and function are later slices (the exec container).
LEVELS = ("replay", "snippet", "function")
LEVEL_WORDS = {"replay": "replayed call (CodeCop's harness, the library, generated inputs)", "snippet": "lifted snippet",
               "function": "your function"}
RAN_KEYS = ("what", "file", "lines", "spans", "sha256", "image", "libs", "missing", "audit", "runtime")
# Where the size a proof was measured at came from (expected.py): a learning, a line of the code, a stated default, or a
# table's row count known for real (the real catalog, or the data profile's count from it or from the user)
SIZED_BY = ("note", "code", "default", "catalog", "profile")
# Reason codes every kind may use without a prefix, with the state each belongs to.
GENERIC_REASONS = {
    "verified": "fixed",                    # measured: the fix gains beyond the spread, and the sameness check held
    "no_gain_measured": "blocked",          # measured: no fix gains beyond the spread of the repeated runs
    "fix_results_differ": "blocked",        # a fix gained, the sameness check failed: a trade-off, never fixed
    "no_variant_proposed": "blocked",       # nothing was proposed to measure
    "fix_not_asked": "blocked",             # measured, the fix never asked for (budget or a free pass; fixasked.py)
    "not_asked": "not_judged",              # waits on the agent: not asked yet (the run budget, or --no-agent)
    "agent_no_answer": "not_judged",
    "agent_failed": "not_judged",
    "budget_reached": "not_judged",
    "sandbox_could_not_run": "not_judged",
    "internal_error": "not_judged",         # CodeCop itself failed on this item; the traceback is in errors.log under evidence.error_id
    "needs_production_fact": "not_judged",  # the gain depends on a size or rate nobody measured
    "good_practice": "not_judged",          # replayed, same results, the fix right at any size; the size is assumed ("Good practice")
    "exec_level": "not_judged",             # needs a higher proof level (a lifted snippet) than replay; the detail in evidence.code
    "exec_refused": "not_judged",           # the exec container refused the run (a fork, or the audit saw a network call or a write
                                            # outside the scratch directory); evidence.code
    "exec_could_not_run": "not_judged",     # the exec container could not run it; evidence.code from exec.CODES (cannot_lift, ...)
    "already_cheap_measured": "nothing_to_gain",
    "negligible_gain": "nothing_to_gain",   # "Low value fix": verified, the saving is negligible at the plausible size
    # the review before a measured fix is called proven (sceptic.py)
    "review_not_a_finding": "nothing_to_gain",
    "review_fix_not_proven": "blocked",
    "measured_not_reviewed": "not_judged",
}
GENERIC_WORDS = {
    "verified": "a fix gains beyond the spread, same result",
    "no_gain_measured": "no fix gains beyond the spread",
    "fix_results_differ": "a fix gains, the result differs (a trade-off)",
    "no_variant_proposed": "no fix was proposed",
    "fix_not_asked": "the fix was not asked for yet (budget): a top-up asks it",
    "not_asked": "not asked yet",
    "agent_no_answer": "examined, the agent returned nothing",
    "agent_failed": "its agent call failed",
    "budget_reached": "budget reached before its call",
    "sandbox_could_not_run": "the sandbox could not run it",
    "internal_error": "could not be judged: internal error",
    "needs_production_fact": "needs a production fact",
    "good_practice": "good practice: the fix is right at any size, measured only at an assumed one",
    "exec_level": "needs a higher execution level (a lifted snippet)",
    "exec_refused": "the run was refused",
    "exec_could_not_run": "the code could not be run",
    "already_cheap_measured": "already cheap (measured)",
    "negligible_gain": "Low value fix: verified, the saving is negligible at the plausible size",
    "review_not_a_finding": "measured, and not a problem here (the review says why)",
    "review_fix_not_proven": "measured, not proven: part of it was not measured",
    "measured_not_reviewed": "measured, not reviewed yet",
}
STATE_WORDS = {"fixed": "Fixed", "blocked": "Needs another fix", "not_judged": "Could not be judged", "nothing_to_gain": "Nothing to gain"}
HARM_WORDS = {"speed": "speed", "cost": "cost: tokens paid for again on every call (estimated)", "correctness": "correctness bugs under concurrency", "both": "speed and correctness bugs under concurrency"}


def negligible_ms(root) -> float:
    """The one threshold of a "Low value fix" (worth.py): `[blockers] negligible_saved_ms` of codecop.toml, default 0.5 ms."""
    try:
        from ..blockers import settings_of
        from ..heat import config_of
        return float(settings_of(config_of(Path(root)).get("blockers") if root else None).get("negligible_saved_ms", 0.5))
    except Exception:       # noqa: BLE001 -- a config that cannot be read keeps the default
        return 0.5


# The labels a correctness harm is shown under: a wrong result ("Correctness bug"), an error that appears only past a size
# the sandbox reached ("Fails at scale"), or a call or statement that can hang (the kind's own words). The server's words
# are the same (backend kinds.BUG, kinds.SCALE).
BUG = "Correctness bug"
SCALE = "Fails at scale"
# A sub-label of a Good practice row, never a harm: the fix matters under a high rate (`only_at_scale` on the finding, or
# the rule's own entry in `Kind.throughput_rules`).
HIGH_THROUGHPUT = "For high throughput"


def harm_label(kind: str, rule: str = "") -> str:
    """"bug", "scale" or "hang": what a correctness harm of this kind and rule is. A rule's own entry
    (`Kind.rule_harm`) comes first, then the kind's (`harm_is_bug`, `fails_at_scale`)."""
    k = get(kind) if kind else None
    own = ((getattr(k, "rule_harm", None) or {}).get(rule) if rule else None) or ()
    if own:
        return own[1]
    if k is not None and getattr(k, "fails_at_scale", False):
        return "scale"
    return "bug" if k is None or getattr(k, "harm_is_bug", True) else "hang"


def harm_words(kind: str, harm: str, rule: str = "") -> str:
    """The words of a harm for one kind: a rule may have its own (`Kind.rule_harm`), then the kind's (`Kind.harm_words`),
    such as a call that can hang, instead of the shared "correctness bugs under concurrency"."""
    k = REGISTRY.get(kind) if kind else None
    by_rule = ((getattr(k, "rule_harm", None) or {}).get(rule) if rule and harm in ("correctness", "both") else None) or ()
    if by_rule:
        return by_rule[0]
    own = getattr(k, "harm_words", None) or {}
    return own.get(harm) or HARM_WORDS.get(harm, harm)


def rule_of(f: dict) -> str:
    """The rule that made a finding: `rule`, else the transaction kind's `scenario`."""
    v = f.get("rule") or f.get("scenario") or ""
    return v if isinstance(v, str) else ""


def _shown(f: dict) -> bool:
    state = (f.get("outcome") or {}).get("state") if isinstance(f.get("outcome"), dict) else f.get("state")
    return f.get("harm") in ("correctness", "both") and state in ("fixed", "blocked")


# A finding's family when it is not the kind's own sort (Kind.rule_family): its tag in lists and its words in a count.
FAMILY_WORDS = {"logic": "logic bugs (a wrong result of the code's own logic)",
                "row cap": "row caps (a read or a list silently cut short)"}


def family_of(f: dict) -> str:
    """What a finding is, in one word or two: the kind's name, or its rule's own family (a logic bug, a row cap) when the
    kind files findings of another sort (the transaction kind holds the hunts' proved leads)."""
    kind = str(f.get("kind") or "query")
    k = get(kind)
    if k is None:
        return kind
    fam = getattr(k, "family", None)
    got = fam(f) if callable(fam) else None
    return got or (getattr(k, "rule_family", None) or {}).get(rule_of(f)) or kind


def is_bug(f: dict) -> bool:
    """A finding that shows a correctness bug: a correctness harm its outcome showed (fixed or blocked), whose kind or rule
    says the harm is a wrong result. One the review calls rare (likely.py) is labelled so and not counted as one."""
    from ..likely import is_rare
    return _shown(f) and harm_label(f.get("kind") or "", rule_of(f)) == "bug" and not is_rare(f)


def is_scale(f: dict) -> bool:
    """A finding that shows it fails at scale: the sandbox reached the size where it breaks and the review of its code read
    it (showgate.py); not reviewed yet or set aside, it is not one."""
    state = (f.get("outcome") or {}).get("state") if isinstance(f.get("outcome"), dict) else f.get("state")
    return f.get("harm") in ("correctness", "both") and state in ("fixed", "blocked") \
        and harm_label(f.get("kind") or "", rule_of(f)) == "scale"


def high_throughput(f: dict) -> bool:
    """A Good practice row that carries the sub-label "For high throughput"."""
    if f.get("only_at_scale") is True:
        return True
    k = get(f.get("kind") or "")
    return bool(k is not None and rule_of(f) and rule_of(f) in (getattr(k, "throughput_rules", None) or ()))


def correctness_bugs(kinds_meta: dict) -> int:
    """Correctness bugs over every kind (`findings.json` `kinds`, whose harm counts only findings that showed it): one
    figure counted apart from verified fixes. A kind whose correctness harm is its own (a call that can hang, a failure
    past a size) is not one. `bugs`, counted per finding (pipeline.summary), wins over the kind's harm counts."""
    n = 0
    for name, meta in (kinds_meta or {}).items():
        meta = meta or {}
        if isinstance(meta.get("bugs"), int):
            n += meta["bugs"]
            continue
        if harm_label(name) == "bug":
            n += sum(int(v or 0) for h, v in (meta.get("harm") or {}).items() if h in ("correctness", "both"))
    return n


def fails_at_scale(kinds_meta: dict) -> int:
    """Findings that fail past a size the sandbox reached, over every kind: counted apart from fixes and from bugs."""
    return sum(int((meta or {}).get("scale") or 0) for meta in (kinds_meta or {}).values())


class ContractError(ValueError):
    """A kind broke the contract: an unknown state, an unprefixed reason, a proof without a source."""


# --- the registry ------------------------------------------------------------------------------------------------------

class Kind:
    """One kind of finding. Subclass it, set the class attributes, override the hooks you need, and `@register` it."""

    name: str = ""                  # `regex`: lower case, the finding's `kind`, the inventory key under `kinds`
    label: str = ""                 # `Regexes`: the list's name
    one: str = ""                   # `regex`: one item, in sentences
    prefix: str = ""                # `R`: finding ids R-001; one letter or two, unique
    sameness: str = ""              # `same_matches`; default SAMENESS[name]
    default_on: bool = True         # `codecop scan` runs it unless `--skip <name>`
    hidden: bool = False            # never on unless named (`--only <name>`): the test kind
    per_engine: bool = False        # its findings depend on the engine under test: in a multi-engine scan every engine runs
                                    # it; any other kind runs once per scan (sharedkinds.py)
    # The kind's own reason codes: `<name>.<code>` -> (state, the words in report.html). The console has its own words
    # table for these codes; the two are kept in step.
    reasons: dict[str, tuple[str, str]] = {}
    # The kind's measure names: code -> (words, unit). A measure not here is shown as its own text.
    measures: dict[str, tuple[str, str]] = {}
    # One agent question kind in the run budget's queue (budget.py): items per call and the first-run prior per item.
    items_per_call: int = 20
    harm_is_bug: bool = True        # its correctness harm is a wrong result ("Correctness bug"), not a call that can hang
    fails_at_scale: bool = False    # its correctness harm is an error past a size the sandbox reached ("Fails at scale")
    # A rule's own words for its correctness harm: rule -> (words, "bug" | "scale" | "hang"); the finding's `rule` picks it.
    rule_harm: dict[str, tuple[str, str]] = {}
    throughput_rules: tuple[str, ...] = ()     # rules whose Good practice rows carry "For high throughput"
    # What a finding is, when a rule's finding is not of the kind's own sort: rule -> family (a key of FAMILY_WORDS); the
    # transaction kind files the hunts' logic bugs and row caps under its rules (kinds/transaction: rule_family, family)
    rule_family: dict[str, str] = {}
    cost_per_item_usd: tuple[float, float] = (0.03, 0.06)
    own_review: bool = False        # its blocked findings were shown by its own proof (sceptic.py's code-reading review,
                                    # whose set-aside reasons such as client code do not apply, skips them)
    scoped_sites: bool = False      # its count of sites is what `rules` kept (the scope: a PR check's changed elements),
                                    # not the whole inventory `discover` listed
    unit: str = "call site"         # one site, in the count line ("42 call sites", "28 elements")

    # hooks ------------------------------------------------------------------------------------------------------------
    def discover(self, ctx: "Context") -> list[dict]:
        return []

    def rules(self, ctx: "Context", sites: list[dict]) -> list[dict]:
        return []

    def questions(self, ctx: "Context", candidates: list[dict]) -> list[dict]:
        return []

    def ask(self, ctx: "Context", candidates: list[dict], runner) -> None:
        return None

    def verify(self, ctx: "Context", candidates: list[dict]) -> list[dict]:
        return []

    def report_html(self, ctx: "Context", findings: list[dict]) -> str:
        return ""

    def coverage(self, ctx: "Context", sites: list[dict]) -> dict | None:
        """What the kind did not look at, as counts: {line: one compact line, ...detail}; None when it looked at everything."""
        return None

    def handoff(self, finding: dict) -> str:
        return handoff_text(finding)

    # derived ----------------------------------------------------------------------------------------------------------
    @property
    def queue_kind(self) -> str:
        """The budget queue's item kind (and agent step) of this kind's questions."""
        return f"kind_{self.name}"


REGISTRY: dict[str, Kind] = {}


def register(cls):
    """Class decorator: check the kind's attributes and add one instance to the registry (and its question kind to the
    run budget). Registering the same name twice replaces the first (a test may re-register)."""
    k = cls() if isinstance(cls, type) else cls
    if not NAME.fullmatch(k.name or "") or k.name == QUERY:
        raise ContractError(f"kind name {k.name!r}: lower case letters, digits and _, 2 to 24 characters, not `query`")
    if not k.label or not k.one or not re.fullmatch(r"[A-Z]{1,2}", k.prefix or ""):
        raise ContractError(f"kind {k.name}: label, one and a one- or two-letter capital prefix are required")
    taken = {o.prefix: o.name for o in REGISTRY.values() if o.name != k.name}
    if k.prefix in taken or k.prefix in ("Q", "O", "SB", "SC", "G", "J"):
        raise ContractError(f"kind {k.name}: prefix {k.prefix} is taken")
    k.sameness = k.sameness or SAMENESS.get(k.name, "same_output")
    for code, value in (k.reasons or {}).items():
        if not code.startswith(k.name + ".") or not isinstance(value, tuple) or len(value) != 2 or value[0] not in STATES:
            raise ContractError(f"kind {k.name}: reason {code!r} must be `{k.name}.<code>` -> (state, words)")
    REGISTRY[k.name] = k
    from .. import budget
    budget.register_queue_kind(k.queue_kind, step=k.queue_kind, label=k.label.lower(), next_step=f"ask_agent_about_{k.name}",
                               items_per_call=k.items_per_call, cost=k.cost_per_item_usd)
    return cls


def get(name: str) -> Kind | None:
    _load_builtin()
    return REGISTRY.get(name)


def all_kinds() -> list[Kind]:
    _load_builtin()
    return list(REGISTRY.values())


_LOADED = False


def _load_builtin() -> None:
    """The built-in kinds. The family packages (regex, transaction) add their import here."""
    global _LOADED
    if _LOADED:
        return
    _LOADED = True
    from . import testkind  # noqa: F401  (hidden: only on when named)
    from . import regex  # noqa: F401
    from . import transaction  # noqa: F401  (locks and contention)
    from . import calls  # noqa: F401  (outbound calls: client per call, blocking in async, no timeout)
    from . import dbshape  # noqa: F401  (statement shapes the bench measured: counts, substring search, keyset, bulk writes)
    from . import dbconn  # noqa: F401  (database connections: timeouts, pool limits, a connection per task)
    from . import loop  # noqa: F401  (body-sized decode, parse, hash and text work on a shared event loop)
    from . import setup  # noqa: F401  (a schema, template or validator built, or a config file parsed, on every call)
    from . import rls  # noqa: F401  (row-level security policies: per-row auth calls, unindexed policy filters)
    from . import resultset  # noqa: F401  (whole result sets read into memory where a part or a stream is needed)
    from . import migration  # noqa: F401  (migrations of a change that make readers or writers of a table wait)
    from . import scale  # noqa: F401  (statements that fail past a size: an id list past the driver's bind-parameter limit)
    from . import ui  # noqa: F401  (the frontend part: interactive elements, product profile, coverage per element)
    from . import llm  # noqa: F401  (requests to language models: prompt cache order, unchecked truncation, reasoning caps)
    from . import listed  # noqa: F401  (an entry missing from a list the fix history shows is forgotten: history.py's rules)
    from . import smaller  # noqa: F401  (where the repository could lose code: copies, duplicates, unused code, long files)


def parse_list(text: Any) -> list[str]:
    if text is None:
        return []
    items = text if isinstance(text, (list, tuple)) else str(text).split(",")
    return [str(t).strip().lower() for t in items if str(t).strip()]


def selection(only: Any = None, skip: Any = None, settings: dict | None = None) -> list[str]:
    """The kinds a scan runs, `query` included when it runs. `--only a,b` runs exactly those; `--skip a` drops one; the
    default is `query` and every kind whose `default_on` is true and is not `enabled = false` under `[kinds.<name>]` in
    codecop.toml. A hidden kind runs only when named in `--only`. Unknown names raise ContractError."""
    known = {QUERY} | {k.name for k in all_kinds()}
    want, drop = parse_list(only), parse_list(skip)
    bad = [n for n in want + drop if n not in known]
    if bad:
        raise ContractError(f"unknown kind {', '.join(bad)}: one of {', '.join(sorted(n for n in known if not (get(n) and get(n).hidden)))}")
    if want:
        chosen = [n for n in [QUERY] + [k.name for k in all_kinds()] if n in want]
    else:
        cfg = settings or {}
        chosen = [QUERY] + [k.name for k in all_kinds() if k.default_on and not k.hidden
                            and (cfg.get(k.name) or {}).get("enabled", True) is not False]
    return [n for n in chosen if n not in drop]


# --- the contract's builders -------------------------------------------------------------------------------------------

def site_id(kind: str, file: str, symbol: str, text: str) -> str:
    """A call site's stable id for a kind: the same file, function and text give the same id across runs."""
    h = hashlib.sha256("\n".join([kind, file or "", symbol or "", text or ""]).encode("utf-8", "replace")).hexdigest()
    return f"{kind[:3]}{h[:13]}"


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def measure(name: str, unit: str, before: float | None, after: float | None, *, better: str = "lower", of: float | None = None,
            spread_before: tuple | list | None = None, spread_after: tuple | list | None = None, runs: int | None = None,
            verdict: bool = True) -> dict:
    """One named measure, before and after the fix. `ratio` is after / before (None when before is 0 or a side is missing);
    `of`: the whole a count is out of (lost updates of 1,600); `spread_*`: [low, high] over the repeated runs; `verdict`:
    whether the verdict rests on it (a tail latency is shown, never judged)."""
    if better not in BETTER:
        raise ContractError(f"measure {name}: better must be lower or higher")
    b, a = _num(before), _num(after)
    out: dict = {"name": name, "unit": unit, "better": better, "before": b, "after": a,
                 "ratio": round(a / b, 6) if a is not None and b else None, "verdict": bool(verdict)}
    if _num(of) is not None:
        out["of"] = _num(of)
    spread = {}
    for key, rng in (("before", spread_before), ("after", spread_after)):
        if rng and len(rng) == 2 and all(_num(x) is not None for x in rng):
            spread[key] = [float(min(rng)), float(max(rng))]
    if spread or runs:
        out["spread"] = {**spread, **({"runs": int(runs)} if runs else {})}
    return out


def sameness(check: str, held: bool | None, *, compared: int | None = None, differed: int | None = None, basis: str = "",
             mode: str = "", rtol: float | None = None, atol: float | None = None, max_diff: float | None = None) -> dict:
    """The sameness check: its kind-specific name (same_rows, same_matches, same_final_state, ...), whether it held (None:
    not compared), how many were compared and how many differed, and the basis in a few words (cut to 120 characters).
    `mode`: exact | tolerance (with rtol, atol and the largest difference seen): tolerance is never worded as exact."""
    out: dict = {"check": check, "held": held}
    if mode:
        if mode not in ("exact", "tolerance"):
            raise ContractError(f"sameness mode {mode!r}: exact or tolerance")
        out["mode"] = mode
        for key, v in (("rtol", rtol), ("atol", atol), ("max_diff", max_diff)):
            if _num(v) is not None:
                out[key] = float(v)
    if compared is not None:
        out["compared"] = int(compared)
    if differed is not None:
        out["differed"] = int(differed)
    if basis:
        out["basis"] = str(basis)[:120]
    return out


def proof(*, source: str, measures: list[dict], same: dict | None = None, runtime: dict | None = None, scale: dict | None = None,
          schedule: dict | None = None, series: list[dict] | None = None, inputs: dict | None = None, level: str = "",
          sized_by: dict | None = None, ran: dict | None = None) -> dict:
    """The proof unit (docs/kinds.md "proof"). `runtime`: {engine, version, settings{name: value}} (settings that flatter
    the numbers, such as fsync off, are printed); `scale`: {name, unit, points[], at} what it was measured at; `schedule`:
    {name: value} facts of a concurrent schedule (sessions, operations, hot_rows, think_ms, ...); `series`: curves
    [{name, x_unit, y_unit, points[[x, y]]}] (time against input size); `inputs`: {family, typical, observed} words."""
    if source not in SOURCES:
        raise ContractError(f"proof source {source!r}: one of {', '.join(SOURCES)}")
    out: dict = {"schema_version": SCHEMA_VERSION, "source": source, "measures": [m for m in measures or [] if isinstance(m, dict)]}
    if same:
        out["sameness"] = same
    for key, value in (("runtime", runtime), ("scale", scale), ("schedule", schedule), ("series", series), ("inputs", inputs)):
        if value:
            out[key] = value
    if level:
        if level not in LEVELS:
            raise ContractError(f"proof level {level!r}: one of {', '.join(LEVELS)}")
        out["level"] = level
    if sized_by:
        # {key, typical, max, judged_at, source: note|code|default, ref}: the size the proof was judged at and where it came from
        if sized_by.get("source") not in SIZED_BY:
            raise ContractError(f"proof sized_by.source: one of {', '.join(SIZED_BY)}")
        out["sized_by"] = {k: v for k, v in sized_by.items() if k in ("key", "typical", "max", "judged_at", "source", "ref", "question", "about")
                           and v not in (None, "")}
    if ran:
        # what ran in the exec container (level snippet or function): the lines and their hash, the image, the libraries'
        # versions, the audit counts
        out["ran"] = {k: v for k, v in ran.items() if k in RAN_KEYS and v not in (None, "")}
    return out


def outcome(kind: str, state: str, reason: str, *, source: str = "sandbox", evidence: dict | None = None,
            next_step: str = "") -> dict:
    """An outcome in the shared shape (bundle `$defs.outcome`). The reason is a generic code (GENERIC_REASONS) or the
    kind's own `<kind>.<code>`; either must belong to the state."""
    if state not in STATES:
        raise ContractError(f"state {state!r}: one of {', '.join(STATES)}")
    if state == "blocked" and source == "claimed":
        # "Problem found, no fix yet" needs a measured problem: a rule's reading of the code is not_judged at most
        raise ContractError(f"reason {reason}: blocked needs a measured problem, not a claim")
    if reason in GENERIC_REASONS:
        if GENERIC_REASONS[reason] != state:
            raise ContractError(f"reason {reason} belongs to {GENERIC_REASONS[reason]}, not {state}")
    else:
        k = get(kind)
        own = (k.reasons if k else {}).get(reason)
        if not reason.startswith(kind + ".") or own is None:
            raise ContractError(f"reason {reason!r}: a generic code or one `{kind}.<code>` the kind registered")
        if own[0] != state:
            raise ContractError(f"reason {reason} belongs to {own[0]}, not {state}")
    out = {"state": state, "reason": reason, "from": source, "evidence": dict(evidence or {})}
    if next_step:
        out["next_step"] = next_step
    return out


FIX_OPTIONS_MAX = 6     # the most ranked fix options a finding carries


def finding(kind: str, *, id: str, title: str, site: dict, outcome: dict, proof: dict | None = None, harm: str = "speed",
            severity: str = "medium", confidence: str = "medium", summary: str = "", origin: dict | None = None,
            fix: dict | None = None, extra: dict | None = None) -> dict:
    """One finding of a kind, in the findings.json shape. `id`: the call site's stable id (site_id); `site`: {file, line,
    symbol}; `fix`: {change (a code), before, after} short texts of the best fix (shown as a diff; never SQL here);
    `extra`: the kind's own fields (its custom panels read them). The finding id (R-001) is given by the pipeline."""
    if harm not in HARMS:
        raise ContractError(f"harm {harm!r}: one of {', '.join(HARMS)}")
    state = (outcome or {}).get("state")
    status = "verified" if state == "fixed" else "unverified"
    out = {"kind": kind, "id": id, "title": str(title)[:200], "severity": severity, "confidence": confidence, "status": status,
           "summary": str(summary)[:300], "harm": harm, "site": {k: site.get(k) for k in ("file", "line", "symbol") if site.get(k) is not None},
           "tables": [], "outcome": outcome, "origin": origin or {"role": "unknown", "kind": "unknown", "entry_points": [], "verified": False}}
    if proof:
        out["proof"] = proof
    if fix:
        out["fix"] = {k: str(v)[:4000] for k, v in fix.items() if isinstance(v, str)}
        opts = [o for o in fix.get("options") or [] if isinstance(o, dict)][:FIX_OPTIONS_MAX]
        if opts:        # ranked alternatives, each {id, title, why, tradeoffs, fits_when, words, before, after, recommended}
            out["fix"]["options"] = [{**{k: str(v)[:4000] for k, v in o.items() if isinstance(v, str)}, "recommended": o.get("recommended") is True}
                                     for o in opts]
    if extra:
        out.update({k: v for k, v in extra.items() if k not in out})
    return out


# --- today's query findings, mapped onto the proof unit --------------------------------------------------------------

def query_proof(f: dict, engine: str = "", version: str = "") -> dict | None:
    """The proof unit of one query finding, from the fields it already has (report.build_findings): the best variant's
    rows and bytes read and time at the largest scale, the same-rows check, the scales. None when nothing was measured.
    The query's own fields stay as they are: this is an added view, never a replacement."""
    variants = [v for v in f.get("variants") or [] if isinstance(v, dict) and v.get("scales")]
    if not variants:
        return None
    v = next((x for x in variants if x.get("verdict") == "win"), variants[0])
    last = v["scales"][-1] or {}
    b, a = last.get("baseline") or {}, last.get("variant") or {}
    if not b.get("ok"):
        return None
    ms = []
    for key, unit in (("read_rows", "rows"), ("read_bytes", "bytes")):
        if _num(b.get(key)) is not None and _num(a.get(key)) is not None:
            ms.append(measure(key, unit, b[key], a[key]))
    if _num(b.get("duration_ms")) is not None and _num(a.get("duration_ms")) is not None:
        rb = [x for x in ((b.get("runs_detail") or {}).get("duration_ms") or []) if _num(x) is not None]
        ra = [x for x in ((a.get("runs_detail") or {}).get("duration_ms") or []) if _num(x) is not None]
        ms.append(measure("duration_ms", "ms", b["duration_ms"], a["duration_ms"], spread_before=(min(rb), max(rb)) if rb else None,
                          spread_after=(min(ra), max(ra)) if ra else None, runs=max(len(rb), len(ra)) or None, verdict=False))
    match = v.get("results_match")
    held = True if match is True else False if match is False else None
    rows = [s.get("rows") for s in v["scales"] if _num(s.get("rows")) is not None]
    return proof(source="sandbox", measures=ms,
                 same=sameness("same_rows", held, compared=int(b["result_rows"]) if _num(b.get("result_rows")) is not None else None,
                               basis=str(v.get("compared") or "")[:120]),
                 runtime={"engine": engine, "version": version} if engine else None,
                 scale={"name": "table rows", "unit": "rows", "points": rows, "at": rows[-1]} if rows else None)


def with_query_contract(data: dict) -> dict:
    """findings.json with `kind: query`, `harm: speed` and `proof` on every query finding (old fields untouched)."""
    for f in data.get("findings") or []:
        if not isinstance(f, dict) or f.get("kind") not in (None, QUERY):
            continue
        f["kind"] = QUERY
        f.setdefault("harm", "speed")
        if "proof" not in f:
            p = query_proof(f, data.get("engine") or "", data.get("engine_version") or "")
            if p:
                f["proof"] = p
    return data


# --- words, for report.html and the hand-off ---------------------------------------------------------------------------

def reason_words(kind: str, reason: str) -> str:
    if reason in GENERIC_WORDS:
        return GENERIC_WORDS[reason]
    k = get(kind)
    own = (k.reasons if k else {}).get(reason)
    return own[1] if own else reason.split(".", 1)[-1].replace("_", " ")


def measure_words(kind: str, name: str) -> str:
    k = get(kind)
    own = (k.measures if k else {}).get(name) or COMMON_MEASURES.get(name)
    return own[0] if own else name.replace("_", " ")


COMMON_MEASURES = {"read_rows": ("rows read", "rows"), "read_bytes": ("bytes read", "bytes"), "duration_ms": ("time", "ms"),
                   "throughput": ("operations per second", "ops/s")}
SAMENESS_WORDS = {"same_rows": "same rows", "same_matches": "same matches", "same_final_state": "same final state",
                  "same_output": "same output", "same_schema": "same schema"}


def _fmt(n: Any) -> str:
    x = _num(n)
    if x is None:
        return "?"
    if abs(x) >= 1000 or x == int(x):
        return f"{x:,.0f}"
    return f"{x:.3g}"


def ratio_words(m: dict) -> str:
    """`x7.5` (higher is better and grew), `-87%` style is left to the console; here: `to 0`, `x0.13`, `x7.5`."""
    if m.get("after") == 0 and m.get("before"):
        return "to 0"
    r = m.get("ratio")
    return f"x{r:.3g}" if isinstance(r, (int, float)) else ""


def proof_lines(kind: str, p: dict | None) -> list[str]:
    """The proof as short lines (hand-off, MCP, terminal): measures, sameness, scale or schedule, runtime, source."""
    if not p:
        return ["Proof: none (nothing was measured)"]
    out = [f"Evidence: {p.get('source')}"]
    for m in p.get("measures") or []:
        of = f" of {_fmt(m['of'])}" if m.get("of") is not None else ""
        sp = m.get("spread") or {}
        spread = ""
        if sp.get("after") or sp.get("before"):
            spread = f" (runs {sp.get('runs') or '?'}: before {_fmt((sp.get('before') or [None])[0])}-{_fmt((sp.get('before') or [None, None])[-1])}, " \
                     f"after {_fmt((sp.get('after') or [None])[0])}-{_fmt((sp.get('after') or [None, None])[-1])})"
        out.append(f"- {measure_words(kind, m.get('name', ''))}: {_fmt(m.get('before'))} -> {_fmt(m.get('after'))} {m.get('unit', '')}{of} "
                   f"{ratio_words(m)}{spread}{'' if m.get('verdict', True) else ' (shown, not judged)'}".rstrip())
    s = p.get("sameness") or {}
    if s:
        held = {True: "held", False: "did not hold", None: "not compared"}.get(s.get("held"))
        counts = f", {s['differed']} of {s['compared']} differed" if s.get("compared") is not None and s.get("differed") is not None \
            else (f", {s['compared']} compared" if s.get("compared") is not None else "")
        out.append(f"Sameness: {SAMENESS_WORDS.get(s.get('check'), str(s.get('check')).replace('_', ' '))} {held}{counts}"
                   + (f" ({s['basis']})" if s.get("basis") else "")
                   + (f", within a tolerance (rtol {s.get('rtol', 0):g}, largest difference {s.get('max_diff', 0):g}), not exact"
                      if s.get("mode") == "tolerance" else ", exact" if s.get("mode") == "exact" else ""))
    if p.get("scale"):
        sc = p["scale"]
        out.append(f"Measured at: {sc.get('name')} {_fmt(sc.get('at'))} {sc.get('unit') or ''}".rstrip())
    if p.get("schedule"):
        out.append("Schedule: " + ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in p["schedule"].items()))
    if p.get("level"):
        ran = p.get("ran") or {}
        where = ""
        if ran.get("spans"):
            where = ", " + "; ".join(f"{sum(b - a + 1 for a, b in sp)} lines of {f}" for f, sp in list(ran["spans"].items())[:3])
        out.append(f"Proven by: {LEVEL_WORDS.get(p['level'], p['level'])}{where}"
                   + (f" (hash {str(ran['sha256'])[:12]}, {ran.get('image')}" + (", " + ", ".join(f"{k} {v}" for k, v in (ran.get("libs") or {}).items())
                                                                              if ran.get("libs") else "") + ")" if ran.get("sha256") else ""))
    sb = p.get("sized_by") or {}
    if sb:
        words = {"note": "a learning", "code": "a line of the code", "default": "an assumption (a stated default)"}.get(sb.get("source"), "?")
        out.append(f"Sized by {words}: {str(sb.get('key') or '').replace('_', ' ')} typical {_fmt(sb.get('typical'))}, largest "
                   f"{_fmt(sb.get('max'))}, judged at {_fmt(sb.get('judged_at'))}" + (f" ({sb['ref']})" if sb.get("ref") else "")
                   + (f"; open question {sb['question']}" if sb.get("question") else ""))
    rt = p.get("runtime") or {}
    if rt:
        out.append(f"Runtime: {rt.get('engine', '')} {rt.get('version', '')}".rstrip()
                   + (" (" + ", ".join(f"{k} {v}" for k, v in (rt.get("settings") or {}).items()) + ")" if rt.get("settings") else ""))
    return out


def option_lines(options: list, ident: str = "") -> list[str]:
    """A finding's ranked fix options, numbered, the recommended one marked, each with why, trade-offs, when it fits and
    its snippet; the line to give a coding agent to apply one. The console's hand-off says the same (backend kinds.py)."""
    opts = [o for o in options if isinstance(o, dict)]
    if not opts:
        return []
    rec = next((i for i, o in enumerate(opts, 1) if o.get("recommended")), 1)
    out = [f"Fix options ({len(opts)}; option {rec} recommended):"]
    for i, o in enumerate(opts, 1):
        out.append(f"{i}. {o.get('title') or o.get('id')}" + (" [recommended]" if o.get("recommended") else ""))
        out += [f"   {k}: {o[f]}" for k, f in (("Why", "why"), ("Trade-offs", "tradeoffs"), ("Fits when", "fits_when"), ("Do", "words")) if o.get(f)]
        out += [f"   - {x}" for x in str(o.get("before") or "").splitlines()] + [f"   + {x}" for x in str(o.get("after") or "").splitlines()]
    out.append(f'To apply one, tell your coding agent: "Apply option {rec} of {ident}" (or another number).' if ident else
               f'To apply one, tell your coding agent: "Apply option {rec}" (or another number).')
    return out


LOWER_VALUE = "Lower value"     # a finding its kind rates `worth.level` low: real, likely not worth doing first
MAY_BE_WRONG = "May be wrong"   # a finding its kind rates `worth.level` medium: a real pattern with a named doubt


def check_lines(f: dict) -> list[str]:
    """A finding's named doubts and what to check before fixing it (the llm kind's doubts.py), when it carries them."""
    ds = [d for d in f.get("doubts") or [] if isinstance(d, dict) and d.get("why")]
    out = [f"{MAY_BE_WRONG} because {d['why']}. Check: {d.get('check') or f.get('check') or ''}".rstrip(" :") for d in ds]
    if isinstance(f.get("check"), str) and f["check"]:
        out.append(f"Check before fixing: {f['check']}")
    return out


def handoff_text(f: dict) -> str:
    """The generic hand-off of a finding of any kind: where, what, the state, the proof, the fix. Plain text."""
    kind = f.get("kind") or QUERY
    site = f.get("site") or {}
    o = f.get("outcome") or {}
    lines = [f"{f.get('finding') or f.get('id')} [{kind}] {site.get('file', '')}:{site.get('line', '')} {site.get('symbol') or ''}".rstrip(),
             f"{f.get('title', '')}",
             f"State: {STATE_WORDS.get(o.get('state'), o.get('state') or 'unknown')}"
             + (f" ({reason_words(kind, o['reason'])})" if o.get("reason") else "")]
    if o.get("reason") == "good_practice":      # its own group, said as that: never a fix, never a size question
        from ..fixgroups import GOOD_PRACTICE
        from ..precision import good_practice_words
        lines[-1] = f"State: {GOOD_PRACTICE}, not counted as a fix ({good_practice_words(f)})"
    if o.get("reason") == "good_practice" and high_throughput(f):
        lines[-1] += f" [{HIGH_THROUGHPUT}]"
    if f.get("harm") in ("correctness", "both"):
        lines.append(f"Harm: {harm_words(kind, f['harm'], rule_of(f))}")
    w = f.get("worth") if isinstance(f.get("worth"), dict) else {}
    if w.get("level") == "low":     # still a finding, listed after the others (docs/kinds.md, Worth)
        lines.append(f"Worth: {LOWER_VALUE.lower()}" + (f" ({w['why']})" if w.get("why") else ""))
    lines += check_lines(f)
    h = f.get("heat") if isinstance(f.get("heat"), dict) else None
    if h and h.get("words"):
        lines.append(f"How often it runs: {h['words']} [{h.get('source') or 'none'}, {h.get('confidence') or 'low'} confidence]")
    lines += proof_lines(kind, f.get("proof"))
    fix = f.get("fix") or {}
    if fix.get("options"):
        lines += option_lines(fix["options"], f.get("finding") or f.get("id") or "")
    else:
        if fix.get("words"):
            lines.append(f"Fix: {fix['words']}")
        if fix.get("before") or fix.get("after"):
            lines.append("Fix:" if not fix.get("words") else "As code:")
            lines += [f"- {x}" for x in str(fix.get("before") or "").splitlines()] + [f"+ {x}" for x in str(fix.get("after") or "").splitlines()]
    lines.append("Claims hold for the measured inputs or schedule only; production size and rate are not judged.")
    return "\n".join(lines)


# --- the pipeline's context --------------------------------------------------------------------------------------------

@dataclass
class Context:
    """What a kind's hooks get. `settings`: the `[kinds.<name>]` table of codecop.toml; `run`: the scan's budget.Run (None
    without an agent); `verdicts`: the per-item answer store (verdicts.Store, shared with the query pipeline)."""
    root: Path
    out_dir: Path
    kind: str
    settings: dict = field(default_factory=dict)
    inventory: dict | None = None
    run: Any = None
    verdicts: Any = None
    no_agent: bool = False
    fresh: Any = False
    by_lang: dict = field(default_factory=dict)
    log: Any = None

    def say(self, text: str) -> None:
        if self.log:
            self.log(text)

    def sites(self) -> list[dict]:
        sec = ((self.inventory or {}).get("kinds") or {}).get(self.kind) or {}
        from .. import changed      # a --changed-since scan: the sites the change can reach (changed.kind_scope)
        return changed.kind_sites(self.kind, [s for s in sec.get("sites") or [] if isinstance(s, dict)])

    def item(self, ref: str, *, label: str = "", file: str = "", line: int = 0, path: bool = False, score: float = 0.0,
             units: int = 1, why: str = "") -> dict:
        """One budget item (budget.item) of this kind's question: one call site the agent would judge."""
        from .. import budget
        return budget.item(f"kind_{self.kind}", ref, label=label, file=file, line=line, path=path, score=score, units=units, why=why)

    def answer_key(self, text: str, *, runtime: str = "", version: str = "", prompt_version: str = "") -> str:
        """The verdict store's key of one item: its text (pattern, transaction shape), runtime and prompt version."""
        from .. import verdicts
        return verdicts.key(f"kind_{self.kind}", hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16], [], {}, runtime,
                            version, prompt_version)

    def answer(self, key: str) -> dict | None:
        from .. import verdicts
        if self.verdicts is None or verdicts.wants_fresh(self.fresh):
            return None
        return self.verdicts.get(key)

    def remember(self, key: str, record: dict) -> None:
        if self.verdicts is not None:
            self.verdicts.put(key, {"kind": f"kind_{self.kind}", **record})
