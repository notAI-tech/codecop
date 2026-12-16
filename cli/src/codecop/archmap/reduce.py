"""The ladder for values worked out in application code (`codecop arch build --agent`).

Per value (slice.py): inputs -> steps -> output. Parsed first: a step that only hands a name on, a step whose source is a
function holding a parsed statement (its FROM, JOIN and WHERE), a parameter typed as such a function's result. A model
(Sonnet; Opus on a retry) turns each remaining step into clauses of the parsed records' kinds, or, when none fits, one
sentence of at most `clause_words` words. Every claim is checked against its step's lines (cite.py). Rung 1: every step
a clause; 2: some steps a checked sentence; 3: a step neither, after the retry ("computed in code", with the reason).
Answers are kept by the hash of what they depend on (verdicts.Answers), so a second build of unchanged code costs $0.
"""

from __future__ import annotations

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from .. import budget, verdicts
from ..discover.base import is_test_path
from . import cite, templates
from . import slice as slice_mod
from .base import Source, app_sites, entry_id, store_id
from .model import Map, at
from .slice import (ARROW_TYPES, CALL_TYPES, FUNC_TYPES, LANG_OF, MEMBER_TYPES, Func, Step, Value, _params, _walk, _written,
                    call_parts, calls, family, functions, is_seed, mutates, one, parser, path_conds, prop_of, rules, text,
                    uses, values_of)

STEP_REDUCE, STEP_READ = "arch_reduce", "arch_read"
budget.register_queue_kind("arch_step", step=STEP_REDUCE, label="in-code steps", next_step="arch_build_agent",
                           items_per_call=30, cost=(0.004, 0.012), small=True)
budget.register_queue_kind("arch_claim", step=STEP_READ, label="in-code claims to re-read", next_step="arch_build_agent",
                           items_per_call=25, cost=(0.002, 0.005), small=True)

REDUCE_PROMPT = """You turn steps of application code into SQL-like clauses. Each function below is shown with numbered
lines; its steps are line ranges a parser cut out (what the value depends on). For every step id, give its clauses:
- from: the rows or items the step goes over (expr: the collection as written, e.g. orders)
- where: the condition that KEEPS an item, SQL style (NOT, AND, OR, =, <>, <, >, IS NULL), names as written
  (`if (e.refund) continue` keeps NOT e.refund; `x ? total : total + x.amount` with x.refund keeps NOT x.refund)
- when: the condition that chooses a branch, as in CASE WHEN (an `if` / `elif` / `?:` outside a loop over items)
- measure: what is worked out; agg = sum | count | count_distinct | avg | min | max | expr. expr: the summed
  name or the formula (SUM of line.price: agg sum, expr line.price; `paid - owed`: agg expr; ROUND(..),
  COALESCE(.., 0), CASE WHEN are allowed in expr). A formula may be a call of a function of the code with its
  arguments (`convert(o.total, o.currency, to)`), a lookup (`rates[source]`) or a field copied (`form.amount`):
  agg expr, written as on the lines
- per: the key results are kept under, like GROUP BY (e.g. o.customer_id for `spent[o.customer_id] += ...` or
  `m[user.id] = v`)
- order: a sort (e.g. created_at DESC); limit: a cap or a pick of rows (e.g. first 1); an index into a tuple is
  a formula, not a limit
- setup: the step only starts an accumulator empty or at zero (expr: its name)
- passthrough: the step only hands a value on unchanged
A step may need several clauses (a reduce with a condition gives a measure and a where). Use names exactly as they are
on the step's own lines; never invent names or numbers. When no kind fits the step, give no clauses and write `says`:
one sentence, at most 12 words, one verb, naming only what is on the step's lines (e.g. "Gives the remainder to the
first row after sorting by key."). Also give, per value, its form: number, decision (a yes/no or a choice) or
money (a formula over amounts). Do not use any tool."""

REDUCE_SCHEMA = {"type": "object", "properties": {
    "steps": {"type": "array", "items": {"type": "object", "properties": {
        "id": {"type": "string"},
        "clauses": {"type": "array", "items": {"type": "object", "properties": {
            "c": {"type": "string", "enum": ["from", "where", "when", "measure", "per", "order", "limit", "setup", "passthrough"]},
            "agg": {"type": "string"}, "expr": {"type": "string"}}, "required": ["c"]}},
        "says": {"type": "string"}}, "required": ["id", "clauses"]}},
    "values": {"type": "array", "items": {"type": "object", "properties": {
        "value": {"type": "string"}, "form": {"type": "string", "enum": ["number", "decision", "money"]}},
        "required": ["value", "form"]}}},
    "required": ["steps"]}

RETRY_NOTE = """These steps were answered before and the answer failed a check against the lines (the reason is given per
step). Read the lines again (you may open the file with Read for context) and answer them again: clauses that the lines
hold exactly, or one sentence of at most 12 words."""

PROMPT_VERSION = verdicts.prompt_version(REDUCE_PROMPT, json.dumps(REDUCE_SCHEMA, sort_keys=True), RETRY_NOTE)
READ_VERSION = verdicts.prompt_version(cite.READER_PROMPT, json.dumps(cite.READER_SCHEMA, sort_keys=True))
PASS_RX = re.compile(r"^\s*(?:return\s+)?(?:[\w$]+\s*:\s*)?[\w$.]+\s*[,;]?\s*$")
# a statement that only starts accumulators: `const m = new Map<..>()`, `t = {}`, `a, b = (defaultdict(float) for _ in range(2))`
EMPTY = (r"(?:\{\s*\}|\[\s*\]|0[FfLlDd]?|0\.0[FfDd]?|None|null|nil|undefined|new\s+(?:Map|Set)\s*(?:<.*>)?\s*\(\s*\)|"
         r"(?:collections\.)?defaultdict\([^()]*(?:\([^()]*\))?[^()]*\)|dict\(\)|set\(\)|list\(\)|"
         r"new\s+(?:Hash|Tree|Linked|Concurrent\w*)?(?:Map|Set|List)\s*(?:<.*>)?\s*\(\s*\)|new\s+ArrayList\s*(?:<.*>)?\s*\(\s*\)|"
         r"BigDecimal\.ZERO|make\(\s*(?:map|\[\])[^()]*\)|(?:map\[[^\]]*\]|\[\])[\w.*]+\s*\{\s*\})")
ZEROS = r"\{\s*(?:[\w$]+\s*:\s*(?:0|0\.0|\[\s*\]|null|None|''|\"\")\s*,?\s*)+\}"
# one key's entry started at zero: `if (!m[k]) m[k] = { paid: 0 }`, `m.set(k, { paid: 0 })`
ENTRY_RX = re.compile(rf"^\s*(?:if\s*\(.*?\)\s*)?[\w$.\[\]]+\s*=\s*{ZEROS}\s*;?\s*$|^\s*[\w$.]+\.set\(\s*[^,]+,\s*{ZEROS}\s*\)\s*;?\s*$")
CAST_RX = re.compile(r"^\s*(?:[\w$<>\[\].]+\s+)?[\w$]+\s*:?=\s*(?:[\w$.]+\.\(\*?[\w$.\[\]]+\)|\(\s*[\w$.<>\[\]]+\s*\)\s*[\w$.]+)\s*;?\s*$")
COPY_RX = re.compile(r"^\s*(?:(?:const|let|var)\s+)?[\w$.]+\s*(?::\s*[^=]+)?=\s*[\w$.]+\s*;?\s*$")       # `self.amount = amount`
SETUP_RX = re.compile(rf"^\s*(?:(?:const|let|var|final)\s+)?[\w$,\s<>\[\].]+(?::\s*[^=]+)?:?=\s*\(?\s*{EMPTY}(?:\s+for\s+_\s+in\s+range\(\d+\))?\s*\)?\s*;?\s*$")
# a constant set: `step = 1`, `float fee = 2.5F;`, `msg := "none"`, `ok = true`
LITERAL_RX = re.compile(r"""^\s*(?:(?:const|let|var|final)\s+)?(?:[\w$<>\[\].]+\s+)?([\w$.]+)\s*(?::\s*[^=]+)?:?=\s*"""
                        r"""(-?\d+(?:\.\d+)?[FfDdLl]?|'[^']*'|"[^"]*"|true|false|True|False)\s*;?\s*$""")
SKIP_PATH = re.compile(r"(?:^|/)(?:migrations?|generated|node_modules|dist|build|vendor|__generated__)/|\.d\.ts$|\.min\.js$")
BY_KEY_RX = re.compile(r"^\s*(?:(?:const|let|var)\s+)?[\w$]+\s*(?::[^=]+)?=\s*(?:await\s+)?([A-Z][\w$]*)\.(?:query\.)?"
                       r"(?:get|get_or_404|findByPk|findById)\(\s*([\w$.]+)\s*\)\s*;?\s*$")
PROMISE_ALL_RX =re.compile(r"^\s*(?:(?:const|let|var)\s+)?\[([^\]]*)\]\s*=\s*await\s+Promise\.all\(\s*\[(.*)\]\s*,?\s*\)\s*;?\s*$")


def _top_split(s: str) -> list[str]:
    """`f(a, b), g(c)` -> [`f(a, b)`, `g(c)`]: commas outside brackets."""
    out, d, cur = [], 0, ""
    for ch in s:
        d += {"(": 1, "[": 1, "{": 1, ")": -1, "]": -1, "}": -1}.get(ch, 0)
        if ch == "," and d == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    return [x for x in out + [cur.strip()] if x]


def only_call(flat: str, fn: str) -> bool:
    """The step is only `fn(..)`: assigned, awaited, returned, looped over, with a fetch method after it."""
    m = re.search(rf"(?<![\w$]){re.escape(fn)}\s*\(", flat)
    if not m:
        return True
    i, d = m.end(), 1
    while i < len(flat) and d:
        d += {"(": 1, ")": -1}.get(flat[i], 0)
        i += 1
    head = re.sub(r"(?:\b(?:self|this|[\w$]+)\.)+$", "", flat[:m.start()])
    rest = head + " " + re.sub(r"^(?:\.(?:all|first|one|scalar|scalars|unique|execute|items|values)\(\s*\))+", "", flat[i:])
    rest = re.sub(r"\bawait\b", " ", rest)
    return bool(re.fullmatch(
        r"\s*(?:(?:const|let|var)\s+)?(?:return\s+)?(?:[\w$\[\]{},\s]+(?::[^=]+)?=\s*)?\s*;?\s*"
        r"|\s*for\s*\(?\s*(?:(?:const|let|var)\s+)?[\w$\[\]{},\s()]+\s+(?:in|of)\s*\)?\s*[:{]?\s*", rest))


@dataclass
class StepAnswer:
    clauses: list[dict] = field(default_factory=list)
    says: str = ""
    why: list[str] = field(default_factory=list)       # failed checks ([] = supported)
    model: str = ""
    found: str = "read"
    partial: bool = False      # parsed FROM of a query the step calls; the rest of the step is asked too


@dataclass
class Ladder:
    m: Map
    inv: dict
    src: Source
    settings: dict
    runner: object = None
    answers: verdicts.Answers | None = None
    log: object = print
    funcs: dict[str, list[Func]] = field(default_factory=dict)
    queries: dict[tuple[str, str], dict] = field(default_factory=dict)
    values: list[tuple[Value, bool]] = field(default_factory=list)      # (value, is a helper)
    results: dict[tuple[str, str], StepAnswer] = field(default_factory=dict)    # (func key, step id) -> answer
    stats: dict = field(default_factory=lambda: {"calls": 0, "cached": 0, "cost_usd": 0.0, "retried": 0})
    forms: dict = field(default_factory=dict)          # value name -> number | decision | money (the model's word)
    prefix: dict = field(default_factory=dict)         # (func key, step id) -> parsed FROM of a query the step calls
    callers: list = field(default_factory=list)        # (what a caller hands over: a Value, the callee's func key, {at, by, when, call})
    _computes: dict = field(default_factory=dict)
    _trees: dict = field(default_factory=dict)
    select: list = field(default_factory=list)          # only the values these entry points, stores or name patterns reach
    _picked: object = None
    _declined: set[tuple[str, int]] = field(default_factory=set)

    def selected(self, f: Func) -> bool:
        """No selector: every value. Otherwise a value's function is on the path of a named entry point (its handler
        and the functions its links pass through), reads or writes a named store there, or its name matches a pattern
        (a word or regular expression, case ignored; a pattern with a `/` is matched against the file path)."""
        if not self.select:
            return True
        if self._picked is None:
            names, lines, rxs = set(), set(), []
            for s in self.select:
                q = s.strip().lower()
                stores = {t["id"] for t in self.m.of_type("store") if t["name"].lower() == q}
                ents = {t["id"] for t in self.m.of_type("entry") if t["name"].lower() == q or t["id"].lower() == q
                        or t["name"].lower().endswith(" " + q)}
                for l in self.m.links:
                    if l["to"] in stores or l["from"] in ents:
                        names.update(v.split(".")[-1] for v in l.get("via") or [])
                        if l["from"] in ents or l["from"].startswith("unit:"):
                            lines.add(l.get("at") or "")
                for e in ents:
                    lines.add(self.m.things[e].get("at") or "")
                if not stores and not ents:
                    try:
                        rxs.append(re.compile(s, re.I))
                    except re.error:
                        rxs.append(re.compile(re.escape(s), re.I))
            spots = {}
            for a in lines:
                file, _, ln = a.rpartition(":")
                if ln.split("-")[0].isdigit():
                    spots.setdefault(file, []).append(int(ln.split("-")[0]))
            self._picked = (names, spots, rxs)
        names, spots, rxs = self._picked
        return f.name in names or any(f.lo <= n <= f.hi for n in spots.get(f.file, ())) or self.named(f)

    def named(self, f: Func) -> bool:
        """The selector names this function by a pattern: what it returns is a value to work out even when it is not
        a seed by the usual rules (a sum, a count, a stored column)."""
        if not self.select:
            return False
        if self._picked is None:
            self.selected(f)
        return any(rx.search(f.file if "/" in rx.pattern else f.name) for rx in self._picked[2])

    def all_values(self) -> list[Value]:
        return [v for v, _ in self.values] + [cv for cv, _, _ in self.callers]

    # -- what there is to work out ------------------------------------------------------------------------------------
    def index(self) -> None:
        for rel in self.src.files:
            if not LANG_OF.get(os.path.splitext(rel)[1]) or is_test_path(rel) or SKIP_PATH.search(rel):
                continue
            try:
                data = (self.src.root / rel).read_bytes()
            except OSError:
                continue
            if len(data) > 400_000:
                continue
            for f in functions(rel, data):
                self.funcs.setdefault(f.name, []).append(f)
        known: set[str] = set()
        for _ in range(4):        # a function that hands its parameter to one that changes it changes it too
            got = {name for name, fs in self.funcs.items() if any(mutates(f, known) for f in fs)}
            if got == known:
                break
            known = got
        slice_mod.REPO_FNS.clear()
        slice_mod.REPO_FNS.update(known)
        for s in app_sites(self.inv):
            if not s.get("sql") or s.get("statement") != "select":
                continue
            fn = re.split(r"[.)]", s.get("symbol") or "")[-1].strip()
            if not fn:
                continue
            k = (s["file"], fn)
            have = self.queries.get(k)
            # the main statement of a function: not a follow-up load of related rows
            if have is None or ("parent rows" in (have.get("sql") or "") or "rows above" in (have.get("sql") or "")):
                self.queries[k] = s

    def func(self, name: str, near: str = "") -> Func | None:
        fs = self.funcs.get(name.lstrip(".~")) or []
        same = [f for f in fs if f.file == near]
        if len(same) == 1:
            return same[0]
        lang = family(LANG_OF.get(os.path.splitext(near)[1], ""))
        fs = [f for f in fs if family(f.lang) == lang]
        return fs[0] if len(fs) == 1 else None

    def query_of(self, f: Func | None) -> dict | None:
        return self.queries.get((f.file, f.name)) if f else None

    def computes(self, f: Func, depth: int = 4, seen: set | None = None) -> bool:
        """The function works something out: a seed, a parsed statement, or a call to one (a few calls down)."""
        key = (f.file, f.qual, f.lo)
        if key in self._computes:
            return self._computes[key]
        seen = seen or set()
        if key in seen or depth < 0:
            return False
        seen.add(key)
        got = is_seed(f, rules()) or self.query_of(f) is not None or any(
            self.computes(g, depth - 1, seen) for g in (self.func(c, f.file) for c in calls(f.node, f.src)) if g is not None and g is not f)
        self._computes[key] = got
        return got

    def add_sets(self, columns: set[str], not_product) -> None:
        """Every assignment to a stored column's field (`order.total_cents = ...`), worked out or copied: a `sets`
        link from the function to the store, so a field's writers are all known (parsed)."""
        owner: dict[str, str] = {}
        for s in self.m.of_type("store"):
            for c in s.get("columns") or []:
                if c in columns and (c not in owner or "migrat" in (self.m.things[owner[c]].get("at") or "")):
                    owner[c] = s["id"]
        for fs in self.funcs.values():
            for f in fs:
                if not_product.search(f.file):
                    continue
                for n in _walk(f.node):
                    if n.type not in ("assignment", "assignment_expression", "augmented_assignment", "assignment_statement"):
                        continue
                    left = one(n.child_by_field_name("left"))
                    if left is None or left.type not in MEMBER_TYPES:
                        continue
                    prop = prop_of(left)
                    col = text(prop, f.src) if prop is not None else ""
                    if col in owner:
                        self.m.link({"type": "sets", "from": self.unit(f), "to": owner[col], "column": col,
                                     "at": at(f.file, n.start_point[0] + 1), "found": "parsed"})

    def collect(self) -> None:
        r = rules()
        not_product = re.compile(r["seed"]["not_product"])
        names = set(self.funcs)
        columns = {c for s in self.m.of_type("store") for c in s.get("columns") or [] if len(c) > 2 and c not in ("id",)}
        self.add_sets(columns, not_product)
        todo: list[tuple[Func, bool, int, list | None]] = []
        for fs in self.funcs.values():
            for f in fs:
                if not_product.search(f.file) or not self.selected(f):
                    continue
                if (is_seed(f, r) or self.named(f)) and not self.query_of(f):
                    todo.append((f, False, 0, None))
                w = _written(f, columns)
                if w:
                    todo.append((f, False, 0, w))
        seen: set[tuple] = set()
        # a selector keeps the paid part small: its helpers are followed `select_depth` calls down (setting)
        depth = int(self.settings.get("select_depth", 2) if self.select else self.settings.get("follow_depth", 6))
        while todo:
            f, helper, d, outputs = todo.pop(0)
            key = (f.file, f.qual, f.lo, outputs is not None)
            if key in seen:
                continue
            seen.add(key)
            for v in values_of(f, names, outputs):
                if not v.steps and not v.rows:
                    continue
                self.values.append((v, helper))
                if d >= depth:
                    continue
                for h in v.helpers:
                    hf = self.func(h, f.file)
                    if hf is None or self.query_of(hf) or not_product.search(hf.file) or not self.computes(hf):
                        continue
                    if (hf.file, hf.qual, hf.lo, False) not in seen:
                        todo.append((hf, True, d + 1, None))
        if self.settings.get("callers", True):
            self.collect_callers(not_product)

    # -- callers: the value as an entry point sees it ----------------------------------------------------------------
    def _tree(self, rel: str):
        if rel not in self._trees:
            try:
                data = (self.src.root / rel).read_bytes()
            except OSError:
                data = b""
            lang = LANG_OF.get(os.path.splitext(rel)[1])
            self._trees[rel] = (parser(lang).parse(data), data, lang) if lang and data else None
        return self._trees[rel]

    def _enclosing(self, rel: str, line: int) -> Func | None:
        """The innermost function holding `line`, named or not (a handler passed inline is named by what holds it)."""
        got = self._tree(rel)
        if got is None:
            return None
        tree, data, lang = got
        best = None
        for n in _walk(tree.root_node):
            if (n.type in FUNC_TYPES or n.type in ARROW_TYPES or n.type == "lambda") and n.child_by_field_name("body") is not None \
                    and n.start_point[0] + 1 <= line <= n.end_point[0] + 1 and (best is None or n.start_byte >= best.start_byte):
                best = n
        if best is None:
            return None
        name, p = "", best
        while p is not None and not name:
            if p.type in ("variable_declarator", "function_declaration", "method_definition", "function_definition", "pair",
                          "assignment_expression", "assignment", "public_field_definition"):
                nm = p.child_by_field_name("name") or p.child_by_field_name("key") or p.child_by_field_name("left")
                name = text(nm, data) if nm is not None else ""
            p = p.parent
        params, ptext = _params(best, data)
        name = re.sub(r"\W+", "_", name).strip("_") or f"line{best.start_point[0] + 1}"
        return Func(rel, name, name, lang, best.start_point[0] + 1, best.end_point[0] + 1, params, ptext, best, data)

    def collect_callers(self, not_product) -> None:
        """Every call of a returned value's function: the statements before the call that make its arguments (a date
        range, a group id, the query the rows come from), the branch it sits in, and the call itself when it passes more
        than names. A caller that is itself a value is named by its value's id, so the chain reads both ways (the outer
        record names the inner one as a helper). At most `callers_max` (setting) call sites per function."""
        names = set(self.funcs)
        most = int(self.settings.get("callers_max", 10))
        own = {(v.func.file, v.func.lo) for v, _ in self.values}
        own_ids: dict[tuple, list[str]] = {}
        for v, _ in self.values:
            own_ids.setdefault((v.func.file, v.func.lo), []).append(self.vid(v.func, v.out + v.tag))
        done: set[str] = set()
        for v, helper in list(self.values):
            f = v.func
            k = self._fkey(f)
            if v.how not in ("", "key") or k in done:
                continue
            done.add(k)
            rx = re.compile(rf"(?<![\w$]){re.escape(f.name)}\s*\(")
            sites = 0
            for rel in self.src.code_files(f.file):
                if is_test_path(rel) or not_product.search(rel) or SKIP_PATH.search(rel) or sites >= most:
                    continue
                for i, line in enumerate(self.src.lines(rel)):
                    if not rx.search(line) or re.match(r"\s*(?:import|from|export\s+\{|export\s+\*)\b", line):
                        continue
                    if rel == f.file and f.lo <= i + 1 <= f.hi:
                        continue
                    cf = self._enclosing(rel, i + 1)
                    if cf is None:
                        continue
                    outer = own_ids.get((cf.file, cf.lo)) or []
                    for call in self._calls_at(cf, f.name, i + 1):
                        args = call.child_by_field_name("arguments")
                        argn = [a for a in (args.named_children if args is not None else []) if a.type != "comment"]
                        need = sorted({u for a in argn for u in uses(a, cf.src)})
                        got = values_of(cf, names, [(f"{f.name}()", call, need, "arg")])
                        if not got:
                            continue
                        cv = got[0]
                        cv.name = f"{cf.qual} -> {f.name}"
                        busy = [a for a in argn if a.type not in ("identifier", "member_expression", "attribute", "this", "self",
                                                                   "undefined", "none", "null", "true", "false")]
                        info = {"at": at(rel, call.start_point[0] + 1, call.end_point[0] + 1), "by": cf, "line": call.start_point[0] + 1,
                                "when": slice_mod.reached_when_at(call, cf.node, cf.src),
                                "call": re.sub(r"\s+", " ", text(call, cf.src)) if busy else "", "values": outer}
                        self.callers.append((cv, k, info))
                        sites += 1
                        for s in cv.steps:          # a function the caller narrows the rows with is inlined: its record is needed
                            for c in s.calls:
                                hf = self.func(c, rel)
                                if hf is None or self.query_of(hf) or hf.name == f.name or (hf.file, hf.lo) in own:
                                    continue
                                for hv in values_of(hf, names):
                                    if hv.steps:
                                        self.values.append((hv, True))
                                own.add((hf.file, hf.lo))

    def _calls_at(self, cf: Func, name: str, line: int) -> list:
        out = []
        for n in _walk(cf.node):
            if n.type in CALL_TYPES and n.start_point[0] + 1 == line:
                prop, _ = call_parts(n)
                if prop is not None and text(prop, cf.src) == name:
                    out.append(n)
        return out

    # -- parsed steps --------------------------------------------------------------------------------------------------
    def query_clause(self, site: dict, fn: str, where_at: str, unpassed: list[str] | None = None) -> dict:
        """A function holding a parsed statement, as one FROM clause holding the statement's clauses. `unpassed`: the
        function's parameters a call leaves out; a clause made only of those does not apply to that call."""
        from ..sqlinfo import parse_tree
        from .forms import Builder, Ctx, _statement_place
        from sqlglot import exp
        tree, holes = parse_tree(site["sql"], site.get("engine") or "")
        inner: list[dict] = []
        table = (site.get("tables") or [""])[0]
        if isinstance(tree, exp.Select):
            place = _statement_place(site)
            inner = Builder(self.m, self.src, {}, {}).clauses(tree, Ctx(self.src, place[0], place[1], place[2], holes), {})
        # a repository function the query's function runs first, result dropped (it may fill the rows read)
        hf = self.func(fn, site["file"])
        for n in (_walk(hf.node) if hf is not None and hf.node is not None else []):
            if n.type in CALL_TYPES and n.start_point[0] + 1 < int(site["line"]) and slice_mod._dropped(n):
                g, _ = call_parts(n)
                name = text(g, hf.src).split(".")[-1] if g is not None else ""
                gf = self.func(name, site["file"]) if name else None
                if gf is not None and gf.name != fn:
                    inner = [{"c": "helper", "unit": self.unit(gf), "record": "", "at": at(hf.file, n.start_point[0] + 1),
                              "found": "parsed", "first": True}] + inner
        out = {"c": "from", "as": fn, "store": store_id(self.m, table) if table else "", "clauses": inner,
               "at": where_at, "found": "parsed", "query_at": at(site["file"], site["line"], site.get("end_line"))}
        if unpassed:
            rx = re.compile(r"(?:^|[_:.])(?:%s)(?:[_.]|$)" % "|".join(map(re.escape, unpassed)))
            skip = [c for c in inner if c["c"] in ("where", "limit", "offset") and
                    (ps := re.findall(r":([\w.]+)", c.get("expr") or "")) and all(rx.search(":" + p) for p in ps)
                    and not re.search(r"[A-Za-z_]\w*\.[A-Za-z_]", re.sub(r":[\w.]+", "", c.get("expr") or ""))]
            if skip:
                left = [c for c in inner if c not in skip]
                if not any(c["c"] in ("limit", "offset") for c in left):       # an order only says which rows a cap keeps
                    left = [c for c in left if c["c"] != "order"]
                out["clauses"] = left
                out["not_passed"] = unpassed
        return out

    def _branch_only(self, hf: Func | None, site: dict) -> bool:
        """The function's statement sits under a condition of the function (an `if` arm, a ternary)."""
        if hf is None or hf.node is None:
            return False
        line = int(site.get("line") or 0)
        best = None
        for n in _walk(hf.node):
            if n.start_point[0] + 1 == line and n.is_named and (best is None or n.end_byte - n.start_byte > best.end_byte - best.start_byte):
                best = n
        return best is not None and bool(path_conds(best, hf.node, hf.src))

    def _unpassed(self, flat: str, fn: str, near: str) -> list[str]:
        """Parameters of `fn` a call on these lines leaves out (`rows(shopId)` of `rows(shopId, options?)`)."""
        hf = self.func(fn, near)
        mm = re.search(rf"(?<![\w$]){re.escape(fn)}\s*\(", flat)
        if hf is None or not mm:
            return []
        i, d = mm.end(), 1
        while i < len(flat) and d:
            d += {"(": 1, ")": -1}.get(flat[i], 0)
            i += 1
        args = _top_split(flat[mm.end():i - 1])
        return hf.params[len(args):] if "..." not in flat[mm.end():i - 1] else []

    def parsed_step(self, v: Value, s: Step) -> StepAnswer | None:
        f = v.func
        flat = " ".join(s.code.split())
        cs = s.calls
        pa = PROMISE_ALL_RX.match(flat)
        if pa and s.hit:          # `const [a, b] = await Promise.all([f(..), g(..)])`: the call in the needed name's place
            names = [x.strip() for x in pa.group(1).split(",")]
            parts = _top_split(pa.group(2))
            pick = [parts[names.index(h)] for h in s.hit if h in names and names.index(h) < len(parts)]
            cs = [c for c in cs if any(re.search(rf"(?<![\w$]){re.escape(c.lstrip('.~'))}\s*\(", p) for p in pick)] or cs
            flat = " ".join(f"{h} = {p}" for h, p in zip(s.hit, pick)) or flat
        for c in cs:
            q = self.query_of(self.func(c, f.file))
            if q is not None and self._branch_only(self.func(c, f.file), q):
                continue          # the statement runs on one branch of that function only: not the rows this call reads
            if q is not None:
                fn = c.lstrip(".~")
                got = StepAnswer([self.query_clause(q, fn, at(f.file, s.lo, s.hi), self._unpassed(flat, fn, f.file))], found="parsed")
                got.partial = not only_call(flat, fn)      # `len({b.x for b in rows()})`: the rest is asked
                return got
        bk = BY_KEY_RX.match(flat)
        if bk:                    # `x = Model.query.get(k)`, `Model.findByPk(k)`: one row by primary key
            model = bk.group(1)
            return StepAnswer([{"c": "from", "store": store_id(self.m, model) if store_id(self.m, model) in self.m.things else "",
                                "expr": model, "at": at(f.file, s.lo, s.hi), "found": "parsed"},
                               {"c": "where", "expr": f"{model}.id = {bk.group(2)}", "at": at(f.file, s.lo, s.hi), "found": "parsed"}],
                              found="parsed")
        if v.how == "arg":        # a caller's `rows = narrow(all, from, to)`: the function it calls is inlined
            for c in cs:
                hf = self.func(c, f.file)
                if hf is not None and hf.name != f.name and only_call(flat, c.lstrip(".~")):
                    return StepAnswer([{"c": "helper", "unit": self.unit(hf), "record": self.vid(hf, ""), "found": "parsed",
                                        "inline": self._fkey(hf)}], found="parsed")
        if s.kind == "output" and PASS_RX.match(flat):
            return StepAnswer([{"c": "passthrough", "expr": s.code.strip().rstrip(",;"), "found": "parsed"}], found="parsed")
        if s.kind == "statement" and s.out and (SETUP_RX.match(flat) or ENTRY_RX.match(flat)):
            return StepAnswer([{"c": "setup", "expr": ", ".join(s.out), "found": "parsed"}], found="parsed")
        lit = LITERAL_RX.match(flat) if s.kind == "statement" else None
        if lit and lit.group(1).split(".")[-1] in {o.split(".")[-1] for o in s.out}:
            # `step = 1`, `float fee = 2.5F`: a constant set, kept (a reset inside a branch decides the value)
            return StepAnswer([{"c": "measure", "agg": "expr", "expr": lit.group(2), "as": lit.group(1), "found": "parsed"}], found="parsed")
        if s.kind == "statement" and CAST_RX.match(flat):          # `req := request.(T)`, `T x = (T) y`: a copy
            return StepAnswer([{"c": "passthrough", "expr": flat.rstrip(";"), "found": "parsed"}], found="parsed")
        cp = COPY_RX.match(flat) if s.kind == "statement" else None
        if cp and not re.search(r"\.(?:length|size|count)\s*;?\s*$", flat):
            target = re.sub(r"^\s*(?:(?:const|let|var)\s+)?([\w$.]+).*$", r"\1", flat)
            if sum(1 for x in v.steps if target in x.out) > 1:
                # a name set again in another step (a branch or a loop resets it): the copy is part of the value
                rhs = flat.split("=", 1)[1].strip().rstrip(";").strip()
                return StepAnswer([{"c": "measure", "agg": "expr", "expr": rhs, "as": target, "found": "parsed"}], found="parsed")
            return StepAnswer([{"c": "passthrough", "expr": flat.rstrip(";"), "found": "parsed"}], found="parsed")
        return None

    def param_sources(self, v: Value) -> list[dict]:
        """A parameter typed as the result of a function holding a parsed statement (`ReturnType<typeof getRows>`)."""
        out = []
        for name in v.inputs:
            mm = re.search(rf"\b{re.escape(name)}\s*\??:\s*[^,]*?typeof\s+([\w$]+)", v.func.param_text)
            if not mm:
                continue
            q = self.query_of(self.func(mm.group(1), v.func.file))
            if q is None:
                continue
            line = v.func.lo + v.func.param_text[:mm.start()].count("\n")
            c = self.query_clause(q, mm.group(1), at(v.func.file, line))
            c["input"] = name
            out.append(c)
        return out

    # -- the model -----------------------------------------------------------------------------------------------------
    def _fkey(self, f: Func) -> str:
        return f"{f.file}#{f.qual}@{f.lo}"

    def _numbered(self, f: Func, lo: int | None = None, hi: int | None = None) -> str:
        ls = self.src.lines(f.file)
        a, b = lo or f.lo, hi or f.hi
        if b - a > 160:
            b = a + 160
        return "\n".join(f"{n}: {ls[n - 1]}" for n in range(a, min(b, len(ls)) + 1))

    def _todo_by_func(self) -> dict[str, tuple[Func, dict[str, Step], list[str]]]:
        """Per function: the steps the model must answer (by id) and the values they belong to."""
        out: dict[str, tuple[Func, dict[str, Step], list[str]]] = {}
        for v in self.all_values():
            k = self._fkey(v.func)
            fn, steps, names = out.setdefault(k, (v.func, {}, []))
            names.append(v.name)
            for s in v.steps:
                sid = f"L{s.lo}-{s.hi}"
                if (k, sid) in self.results or (k, sid) in self.prefix:
                    continue
                got = self.parsed_step(v, s)
                if got is not None and not got.partial:
                    self.results[(k, sid)] = got
                    continue
                if got is not None:
                    self.prefix[(k, sid)] = got.clauses
                steps.setdefault(sid, s)
        return {k: x for k, x in out.items() if x[1]}

    def _payload(self, items: list[tuple[str, Func, dict[str, Step], list[str]]], why: dict | None = None) -> str:
        blocks = []
        for k, f, steps, names in items:
            blocks.append({"function": f"{f.file} {f.qual}", "values": names, "code": self._numbered(f),
                           "steps": [{"id": f"{k}|{sid}", "lines": f"{s.lo}-{s.hi}", "in": s.inn[:20], "out": s.out[:10],
                                      **({"failed": why[(k, sid)]} if why and (k, sid) in why else {})}
                                     for sid, s in steps.items()]})
        return json.dumps(blocks, ensure_ascii=False, indent=0)

    def _ask(self, prompt: str, schema: dict, step: str, items: int, model: str) -> dict | None:
        # A large repository can queue thousands of batches. After a budget refusal,
        # avoid rewriting the ledger for every identical request size. Smaller
        # batches and the independent second read may still fit their own allowance.
        if self.runner is None or (step, items) in self._declined:
            return None
        try:
            self.runner.tell(step, items)
        except AttributeError:
            pass
        try:
            res = self.runner.run(prompt, schema, self.src.root, model=model, max_budget_usd=2.0, timeout_s=900)
        except Exception as e:        # noqa: BLE001 - a call that fails leaves its steps unanswered (rung 3 with the reason)
            if isinstance(self.runner, budget.BudgetRunner) and str(e).startswith("budget reached:"):
                self._declined.add((step, items))
            self.log(f"  {step} call failed: {str(e)[:200]}")
            return None
        self.stats["calls"] += 1
        self.stats["cost_usd"] += res.cost_usd
        return res.output

    def reduce(self, model: str = "sonnet", only: dict | None = None, why: dict | None = None) -> None:
        todo = only if only is not None else self._todo_by_func()
        pending: list[tuple[str, Func, dict[str, Step], list[str], str]] = []
        for k, (f, steps, names) in todo.items():
            mine = {sid: w for (fk, sid), w in (why or {}).items() if fk == k}
            text = self._numbered(f) + "\n" + json.dumps(sorted(steps), ensure_ascii=False) + json.dumps(mine, sort_keys=True)
            ck = self.answers.key(STEP_REDUCE, text, [], PROMPT_VERSION, model) if self.answers else ""
            got = self.answers.get(ck) if self.answers else None
            if got is not None:
                self.stats["cached"] += 1
                self._take(k, steps, got.get("answer") or {}, model)
                continue
            pending.append((k, f, steps, names, ck))
        batches, cur, n = [], [], 0
        per_call = int(self.settings.get("steps_per_call", 30))
        for p in pending:
            if cur and n + len(p[2]) > per_call:
                batches.append(cur)
                cur, n = [], 0
            cur.append(p)
            n += len(p[2])
        if cur:
            batches.append(cur)

        def one(batch):
            prompt = REDUCE_PROMPT + ("\n\n" + RETRY_NOTE if why else "") + "\n\nFunctions (JSON):\n" + \
                self._payload([(k, f, s, nm) for k, f, s, nm, _ in batch], why)
            return batch, self._ask(prompt, REDUCE_SCHEMA, STEP_REDUCE, sum(len(b[2]) for b in batch), model)
        with ThreadPoolExecutor(max_workers=int(self.settings.get("concurrency", 4))) as ex:
            for batch, out in ex.map(one, batches):
                if out is None:
                    continue
                by_func: dict[str, dict] = {}
                for st in out.get("steps") or []:
                    k = str(st.get("id", "")).split("|")[0]
                    by_func.setdefault(k, {"steps": [], "values": out.get("values") or []})["steps"].append(st)
                for k, f, steps, names, ck in batch:
                    ans = by_func.get(k, {"steps": []})
                    if self.answers and ans["steps"]:
                        self.answers.put(ck, {"kind": STEP_REDUCE, "answer": ans, "model": model, "at": verdicts.now()})
                    self._take(k, steps, ans, model)

    def _take(self, k: str, steps: dict[str, Step], ans: dict, model: str) -> None:
        for st in ans.get("steps") or []:
            sid = str(st.get("id", "")).split("|")[-1]
            if sid not in steps:
                continue
            clauses = [{x: c[x] for x in ("c", "agg", "expr") if c.get(x)} for c in st.get("clauses") or [] if c.get("c")]
            self.results[(k, sid)] = StepAnswer(clauses, (st.get("says") or "").strip() if not clauses else "", model=model)
        for v in ans.get("values") or []:
            self.forms[v.get("value", "")] = v.get("form", "number")

    # -- checks --------------------------------------------------------------------------------------------------------
    def check(self) -> None:
        ops = rules()["ops"]
        words = int(self.settings.get("clause_words", 12))
        steps: dict[tuple[str, str], Step] = {}
        for v in self.all_values():
            for s in v.steps:
                steps[(self._fkey(v.func), f"L{s.lo}-{s.hi}")] = s
        claims: list[dict] = []
        for key, a in self.results.items():
            if a.found == "parsed" or key not in steps:
                continue
            s = steps[key]
            a.why = []
            if a.clauses:
                a.clauses = cite.exact_forms(a.clauses, s.code)
                for c in a.clauses:
                    a.why += [f"{cite.claim_text(c)}: {x}" for x in cite.check_clause(c, s.code, ops)]
                if not a.why:          # the step's clauses are read again together: a sum without its filter is "partly"
                    told = [cite.claim_text(c) for c in a.clauses if c["c"] != "passthrough"]
                    if told:
                        claims.append({"key": key, "claim": "; ".join(told), "step": s})
            elif a.says:
                w = cite.check_sentence(a.says, s.names + s.inn + s.out, s.code, words)
                if w:
                    a.why += w
                else:
                    claims.append({"key": key, "claim": a.says, "step": s})
            else:
                a.why = ["no clause and no sentence"]
        self.second_read(claims)

    def second_read(self, claims: list[dict]) -> None:
        todo = []
        for c in claims:
            s = c["step"]
            lines = "\n".join(f"{s.lo + i}: {t}" for i, t in enumerate(s.code.splitlines()))
            ck = self.answers.key(STEP_READ, lines + "\n" + c["claim"], [], READ_VERSION) if self.answers else ""
            got = self.answers.get(ck) if self.answers else None
            if got is not None:
                self.stats["cached"] += 1
                self._verdict(c, got.get("verdict", ""), got.get("why", ""))
                continue
            todo.append((c, lines, ck))
        per = int(self.settings.get("claims_per_call", 25))
        batches = [todo[i:i + per] for i in range(0, len(todo), per)]

        def one(batch):
            items = [{"id": f"q{i}", "lines": lines, "claim": c["claim"]} for i, (c, lines, _) in enumerate(batch)]
            return batch, self._ask(cite.reader_prompt(items), cite.READER_SCHEMA, STEP_READ, len(items), "sonnet")
        with ThreadPoolExecutor(max_workers=int(self.settings.get("concurrency", 4))) as ex:
            for batch, out in ex.map(one, batches):
                got = {a.get("id"): a for a in (out or {}).get("answers") or []}
                for i, (c, lines, ck) in enumerate(batch):
                    a = got.get(f"q{i}")
                    if a is None:
                        self._verdict(c, "", "second read gave no answer")
                        continue
                    if self.answers:
                        self.answers.put(ck, {"kind": STEP_READ, "verdict": a.get("verdict"), "why": a.get("why", ""), "at": verdicts.now()})
                    self._verdict(c, a.get("verdict", ""), a.get("why", ""))

    def _verdict(self, c: dict, verdict: str, why: str) -> None:
        a = self.results[c["key"]]
        if verdict != "supported":
            a.why.append(f"second read: {verdict or 'none'} ({why[:120]})")

    def retry(self) -> None:
        failed = {k: a.why for k, a in self.results.items() if a.why and a.found != "parsed"}
        if not failed:
            return
        todo: dict[str, tuple[Func, dict[str, Step], list[str]]] = {}
        for v in self.all_values():
            k = self._fkey(v.func)
            for s in v.steps:
                sid = f"L{s.lo}-{s.hi}"
                if (k, sid) in failed:
                    fn, steps, names = todo.setdefault(k, (v.func, {}, []))
                    steps[sid] = s
                    if v.name not in names:
                        names.append(v.name)
        self.stats["retried"] = len(failed)
        keep = {k: self.results.pop(k) for k in failed}
        self.reduce("opus", only=todo, why={k: "; ".join(w)[:300] for k, w in failed.items()})
        for k, old in keep.items():
            if k not in self.results:
                self.results[k] = old
        self.check()

    # -- the map -------------------------------------------------------------------------------------------------------
    def _clauses(self, v: Value, given: set[str] = frozenset()) -> tuple[list[dict], list[str], int]:
        """The clauses of a value's steps (parsed, or the model's checked answers), the reasons of steps left in code, and
        the number of sentences."""
        k = self._fkey(v.func)
        f = v.func
        clauses: list[dict] = []
        reasons = []
        sentences = 0
        last_arm: list[str] = []
        for s in v.steps:
            sid = f"L{s.lo}-{s.hi}"
            a = self.results.get((k, sid))
            where = at(f.file, s.lo, s.hi)
            pre = [{**c, "step": sid} for c in self.prefix.get((k, sid)) or []]
            if s.kind != "header" and s.arm != last_arm and s.arm and v.how != "arg":
                # the statements of an else arm: no header line holds its condition, so it is said here (parsed)
                clauses.append({"c": "when", "expr": " AND ".join(s.arm), "at": where, "step": sid, "found": "parsed"})
            if s.kind != "header":
                last_arm = s.arm
            if a is None or a.why:
                reasons.append(("; ".join(a.why) if a else "not answered")[:160])
                clauses += pre
                clauses.append({"c": "in_code", "at": where, "why": reasons[-1], "code_hash": s.hash, "step": sid, "found": "read"})
                continue
            if a.found == "parsed":
                for c in a.clauses:
                    if c["c"] == "passthrough":
                        continue
                    if c.get("inline"):          # a function a caller narrows rows with: its own clauses, at its own lines
                        hv = next((x for x, _ in self.values if self._fkey(x.func) == c["inline"]), None)
                        inner = self._clauses(hv)[0] if hv is not None else []
                        inner = [x for x in inner if x["c"] not in ("from", "setup", "helper") or x.get("store")]
                        clauses.append({**{x: y for x, y in c.items() if x != "inline"}, "at": where, "step": sid, "inlined": True})
                        clauses += inner
                        continue
                    clauses.append({**c, "step": sid, **({} if c.get("at") or c["c"] == "setup" else {"at": where})})
                continue
            check = ["names", "ops", "second_read"] if a.clauses else ["words", "names", "second_read"]
            if a.clauses:
                fn_of_pre = {c.get("as") for c in pre}
                clauses += pre
                mine = []
                for c in a.clauses:
                    if c["c"] == "passthrough" or (c["c"] == "from" and (c.get("expr") in given or
                                                                          any(n and n in (c.get("expr") or "") for n in fn_of_pre))):
                        continue
                    if c.get("expr"):
                        c = {**c, "expr": cite.null_words(c["expr"], s.code)}
                    mine.append({**c, "at": where, "code_hash": s.hash, "step": sid, "found": "read", "check": check, "model": a.model})
                # a sum filed under a key the parser sees (`m[k] += x`, `m.set(k, ..)`) keeps its key
                if s.keys and any(c["c"] == "measure" and (c.get("agg") or "expr") != "expr" for c in mine) \
                        and not any(c["c"] == "per" for c in mine):
                    mine += [{"c": "per", "expr": self._key_source(v, key), "at": where, "step": sid, "found": "parsed"} for key in s.keys[:2]]
                # an intermediate measure names the local it fills (`total_weight = sum(..)`)
                local = [o for o in s.out if "." not in o and o != v.out]
                if len(local) == 1 and v.how != "arg" and s.kind == "statement" and not s.keys:
                    for c in mine:
                        if c["c"] == "measure" and (c.get("agg") or "expr") != "expr" and local[0] not in (c.get("expr") or "") \
                                and local[0] != v.out:
                            c["as"] = local[0]
                clauses += mine
            else:
                sentences += 1
                clauses += pre
                clauses.append({"c": "step", "says": a.says, "in": s.inn[:12], "out": s.out[:6], "at": where, "code_hash": s.hash,
                                "step": sid, "found": "read", "check": check, "model": a.model})
            for h in s.calls:
                hf = self.func(h, f.file)
                if hf is not None and not self.query_of(hf) and hf.name != f.name and not _accessor(hf):
                    clauses.append({"c": "helper", "unit": self.unit(hf), "record": self.vid(hf, ""), "at": where, "found": "parsed"})
        return clauses, reasons, sentences

    def _key_source(self, v: Value, key: str) -> str:
        """A key held in a local copied from a field (`const k = order.customer.id`): the field."""
        for s in v.steps:
            if s.out == [key]:
                m = re.match(rf"^\s*(?:(?:const|let|var)\s+)?{re.escape(key)}\s*(?::[^=]+)?=\s*([\w$.]+)\s*;?\s*$", " ".join(s.code.split()))
                if m:
                    return m.group(1)
        return key

    def via(self, v: Value, own: list[dict]) -> list[dict]:
        """Per caller of the value's function: what it adds (its branch, the statements that make the arguments, the call
        when it passes more than names). A FROM the value already reads is not repeated."""
        k = self._fkey(v.func)
        def shape(c):
            return sorted(str(x.get("expr") or x.get("store") or "") for x in c.get("clauses") or [])
        have = {c["as"]: shape(c) for c in own if c["c"] == "from" and c.get("as")}
        out = []
        for cv, target, info in self.callers:
            if target != k:
                continue
            cl, rs, n = self._clauses(cv)
            cf_file = info["by"].file
            cl = [c for c in cl if not (c["c"] == "from" and c.get("as") in have and have[c["as"]] == shape(c))]
            for c, ln in reversed(info["when"]):
                cl.insert(0, {"c": "when", "expr": c, "at": at(cf_file, ln) if ln else info["at"], "found": "parsed"})
            if info["call"]:
                cl.append({"c": "call", "expr": info["call"][:200], "at": info["at"], "found": "parsed"})
            outer = [x for x in info.get("values") or [] if x != self.vid(v.func, v.out + v.tag)]
            if not cl and not outer:
                continue          # a plain call from code that is no value adds nothing; a value that uses it is named
            cf = info["by"]
            e = self._entry_at(self._entries_by_file().get(cf.file) or [], cf.file, info["line"])
            by = entry_id(self.m, e) if e is not None and entry_id(self.m, e) in self.m.things else (outer[0] if outer else self.unit(cf))
            for i, c in enumerate(cl):
                c["id"] = f"v{len(out) + 1}.{i + 1}"
            out.append({"by": by, "at": info["at"], "rung": 3 if rs else (2 if n else 1), "clauses": cl,
                        **({"in_code": rs} if rs else {}), **({"values": outer} if outer else {})})
        return out

    def _entries_by_file(self) -> dict[str, list[dict]]:
        if not hasattr(self, "_ebf"):
            self._ebf: dict[str, list[dict]] = {}
            for e in self.inv.get("entry_points") or []:
                if e["kind"] != "test":
                    self._ebf.setdefault(e["file"], []).append(e)
        return self._ebf

    def record(self, v: Value) -> tuple[dict, int]:
        f = v.func
        sources = self.param_sources(v)
        given = {c["input"] for c in sources}
        clauses, reasons, sentences = self._clauses(v, given)
        clauses = sources + clauses
        # the value's rung is its own; what a caller adds carries its own rung (a caller's code can be anything)
        via = self.via(v, clauses)
        rung = 3 if reasons else (2 if sentences else 1)
        clauses += self.row_helpers(v, clauses)
        clauses = self.lookups(v, clauses) + clauses
        for i, c in enumerate(clauses):
            c["id"] = f"c{i + 1}"
            c["key"] = verdicts._h("|".join(str(c.get(x, "")) for x in ("c", "agg", "expr", "store", "says", "code_hash")), 8)
        decided = v.rows and v.how == "written"        # a field written in arms is a decision; a returned value keeps its form
        rec = {"form": "decision" if decided else self.forms.get(v.name, "number"), "of": self.vid(f, v.out + v.tag),
               "rung": rung, "inputs": v.inputs, "clauses": clauses}
        if v.rows:
            rec["wins"] = "first"
            rec["rows"] = v.rows
        if via:
            rec["via"] = via
        if v.how == "written":
            rec["writes"] = v.out
        if reasons:
            rec["in_code"] = reasons
        return rec, rung

    def row_helpers(self, v: Value, have: list[dict]) -> list[dict]:
        """A function of the repository called in a parsed row (`THEN convert(o.amount, ..)`): named as a helper, so its
        record is one step away (and put in when it is small)."""
        out, seen = [], {c.get("unit") for c in have if c["c"] == "helper"}
        for row in v.rows:
            for name in re.findall(r"([A-Za-z_$][\w$]*)\s*\(", " ".join(row["when"]) + " " + row["then"]):
                hf = self.func(name, v.func.file)
                if hf is None or hf.name == v.func.name or self.query_of(hf) or _accessor(hf) or not self.computes(hf):
                    continue
                uid = self.unit(hf)
                if uid not in seen:
                    seen.add(uid)
                    out.append({"c": "helper", "unit": uid, "record": self.vid(hf, ""), "at": row["at"], "found": "parsed"})
        return out

    # -- constants put in ----------------------------------------------------------------------------------------------
    def consts(self, rel: str) -> dict[str, tuple[str, str, str]]:
        """Constants of a file: name -> (value as written, `at`). Module-level `const X = {..}` / `X = {..}` / Go
        `const`, `var` / Java `static final`, and class-level ones (also as `Class.X`, `self.X`, `this.X`); values that
        are literals, tables of literals, or short expressions of them (no function, no call but `Object.keys` and
        the like). At most `const_max_chars` (setting) characters each."""
        if not hasattr(self, "_consts"):
            self._consts: dict[str, dict] = {}
        if rel in self._consts:
            return self._consts[rel]
        got = self._tree(rel)
        out: dict[str, tuple[str, str, str]] = {}
        self._consts[rel] = out
        if got is None:
            return out
        tree, data, lang = got
        most = int(self.settings.get("const_max_chars", 600))

        def ok(val) -> bool:
            if val is None:
                return False
            for n in _walk(val):
                if n.type in FUNC_TYPES or n.type in ARROW_TYPES or n.type in ("lambda", "await_expression", "new_expression",
                                                                                  "object_creation_expression", "jsx_element"):
                    return False
                if n.type in CALL_TYPES:
                    fn, _ = call_parts(n)
                    if fn is None or text(fn, data) not in ("keys", "values", "entries", "freeze", "frozenset", "Decimal",
                                                             "asList", "of", "ofEntries", "entry"):
                        return False
            return val.end_byte - val.start_byte <= most

        def put(name: str, val, cls: str = "") -> None:
            if not ok(val):
                return
            v = re.sub(r"\s+", " ", text(val, data)).strip()
            v = re.sub(r"\s+as\s+const$|\s+satisfies\s+[\w<>\[\], ]+$", "", v)
            where = at(rel, val.parent.start_point[0] + 1, val.end_point[0] + 1)
            full = f"{cls}.{name}" if cls else name
            out.setdefault(name, (v, where, full))
            if cls:
                for pre in (cls, "self", "this", "cls"):
                    out.setdefault(f"{pre}.{name}", (v, where, full))

        def top(node, cls: str = "") -> None:
            for c in node.named_children:
                t = c.type
                if t == "export_statement":
                    d = c.child_by_field_name("declaration")
                    if d is not None:
                        top(slice_mod._wrap(d), cls)
                elif t in ("lexical_declaration", "variable_declaration") and (lang == "python" or "const" in text(c, data)[:6]):
                    for d in c.named_children:
                        nm, val = d.child_by_field_name("name"), d.child_by_field_name("value")
                        if d.type == "variable_declarator" and nm is not None and nm.type == "identifier":
                            put(text(nm, data), val, cls)
                elif t == "expression_statement" and lang == "python":
                    a = c.named_children[0] if c.named_children else None
                    if a is not None and a.type == "assignment":
                        nm = a.child_by_field_name("left")
                        if nm is not None and nm.type == "identifier":
                            put(text(nm, data), a.child_by_field_name("right"), cls)
                elif t in ("const_declaration", "var_declaration") and lang == "go":
                    for s in _walk(c):
                        if s.type in ("const_spec", "var_spec"):
                            nm, val = s.child_by_field_name("name"), one(s.child_by_field_name("value"))
                            if nm is not None and val is not None:
                                put(text(nm, data), val, cls)
                elif t == "field_declaration" and lang == "java" and re.search(r"\bstatic\b.*\bfinal\b|\bfinal\b.*\bstatic\b", text(c, data).split("=")[0]):
                    for d in c.named_children:
                        if d.type == "variable_declarator":
                            nm, val = d.child_by_field_name("name"), d.child_by_field_name("value")
                            if nm is not None:
                                put(text(nm, data), val, cls)
                elif t in ("class_definition", "class_declaration", "enum_declaration") and not cls:
                    nm = c.child_by_field_name("name")
                    body = c.child_by_field_name("body")
                    if nm is not None and body is not None:
                        top(body, text(nm, data))
        top(tree.root_node)
        return out

    def shared_consts(self, lang: str) -> dict[str, tuple[str, str, str]]:
        """Constants other files may use: class-level ones as `Class.NAME`, and upper-case module-level names that only
        one file of the language defines."""
        if not hasattr(self, "_shared"):
            self._shared: dict[str, dict] = {}
        if lang not in self._shared:
            got: dict[str, list] = {}
            files = sorted({f.file for fs in self.funcs.values() for f in fs if family(f.lang) == lang})
            for rel in files:
                for name, x in self.consts(rel).items():
                    head = name.split(".")[0]
                    if ("." in name and head not in ("self", "this", "cls")) or re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", name):
                        got.setdefault(name, []).append(x)
            self._shared[lang] = {k: xs[0] for k, xs in got.items() if len({x[1] for x in xs}) == 1}
        return self._shared[lang]

    def lookups(self, v: Value, have: list[dict]) -> list[dict]:
        """Constants the value's steps or rows read, put in as `lookup` clauses with their own lines (a table of rates, a
        fee, a list of states), and the constants those are made of."""
        f = v.func
        mine = {**self.shared_consts(family(f.lang)), **self.consts(f.file)}
        if not mine:
            return []
        code = "\n".join(s.code for s in v.steps) + "\n" + "\n".join(" ".join(r["when"]) + " " + r["then"] for r in v.rows)
        body_text = text(f.node, f.src) if f.node is not None else ""
        out, seen = [], set()
        todo = [code]
        while todo:
            body = todo.pop(0)
            for name, (val, where, full) in mine.items():
                if name in seen or any(o["at"] == where and o["expr"] == val for o in out):
                    continue
                if not re.search(rf"(?<![\w$.]){re.escape(name)}(?![\w$])", body):
                    continue
                if "." not in name and not re.fullmatch(r"[A-Z][A-Z0-9_]*|[A-Z]\w*", name) and (
                        name in f.params or re.search(rf"(?<![\w$.]){re.escape(name)}\s*(?::[^=\n]+)?:?=(?!=)|\bfor\b[^\n]*\b{re.escape(name)}\b", body_text)):
                    continue          # a lower-case name the function binds itself is not the constant
                seen.add(name)
                out.append({"c": "lookup", "name": full, "expr": val, "at": where, "found": "parsed"})
                todo.append(val)
        return out

    def vid(self, f: Func, key: str) -> str:
        return self.m.id("value", f"{f.file}#{f.qual}" + (f".{key}" if key else ""))

    def unit(self, f: Func) -> str:
        uid = self.m.id("unit", f"{f.file}#{f.qual}")
        self.m.add({"id": uid, "type": "unit", "kind": "function", "name": f.qual, "at": at(f.file, f.lo, f.hi), "found": "parsed"})
        return uid

    def to_map(self) -> dict:
        shares = {"1": 0, "2": 0, "3": 0}
        helpers = {"1": 0, "2": 0, "3": 0}
        callers = {"1": 0, "2": 0, "3": 0}
        for v, is_helper in self.values:
            rec, rung = self.record(v)
            vid = rec["of"]
            if vid in self.m.things:
                continue
            f = v.func
            name = f"{f.name}.{v.out}" if v.out else f.qual
            self.m.add({"id": vid, "type": "value", "kind": rec["form"], "name": name, "name_at": at(f.file, v.out_at[0]) if v.out else at(f.file, f.lo),
                        "rung": rung, "at": at(f.file, v.out_at[0], v.out_at[1]), "found": "read", "unit": self.unit(f),
                        **({"helper": True} if is_helper else {})})
            self.m.records.append(rec)
            (helpers if is_helper else shares)[str(rung)] += 1
            for x in rec.get("via") or []:
                callers[str(x["rung"])] += 1
            for c in rec["clauses"] + [c for x in rec.get("via") or [] for c in x["clauses"]]:
                if c.get("store") and c["c"] == "from":
                    self.m.link({"type": "computed_from", "from": vid, "to": c["store"], "clause": c.get("key") or c.get("id", ""), "at": c["at"], "found": "parsed"})
        self.compose()
        self.attach_entries()
        return {"values": shares, "helpers": helpers, "callers": callers}

    def compose(self) -> None:
        """A value built from another value: each `helper` clause names the inner record by id (one step away); when the
        inner record is small (at most `inline_max` clauses and rows, setting) and was stated (rung 1 or 2), its clauses
        and early exits are put in the helper clause too, so the chain reads without opening code. One level only."""
        recs = {r["of"]: r for r in self.m.records if r.get("of")}
        most = int(self.settings.get("inline_max", 8))
        skip = ("id", "key", "check", "model", "code_hash", "step")

        def inner_of(rid: str) -> list[dict] | None:
            r = recs.get(rid)
            if r is None or r.get("rung", 3) >= 3:
                return None
            cl = [c for c in r.get("clauses") or [] if c["c"] not in ("setup", "passthrough", "helper") and not c.get("clauses")]
            if len(cl) + len(r.get("rows") or []) > most or any(c.get("clauses") for c in r.get("clauses") or [] if c["c"] == "from"):
                return None
            out = [{k: v for k, v in c.items() if k not in skip} for c in cl]
            out += [{"c": "when", "expr": " AND ".join(x["when"]), "then": x["then"], "at": x["at"], "found": "parsed"}
                    for x in r.get("rows") or [] if x.get("when")]
            return out
        for r in list(recs.values()):
            put = {c["name"] for c in r.get("clauses") or [] if c["c"] == "lookup"}
            for c in (r.get("clauses") or []) + [c for x in r.get("via") or [] for c in x["clauses"]]:
                if c["c"] == "helper" and c.get("record") and c["record"] != r["of"] and not c.get("clauses") and not c.get("inlined"):
                    got = [x for x in inner_of(c["record"]) or [] if not (x["c"] == "lookup" and x["name"] in put)]
                    if got:
                        c["clauses"] = got

    def attach_entries(self) -> None:
        """A value reaches an entry point when the entry's handler calls its function, or calls a function that does
        (text callers, at most `follow_depth` calls up)."""
        entries = [e for e in self.inv.get("entry_points") or [] if e["kind"] != "test"]
        by_file: dict[str, list[dict]] = {}
        for e in entries:
            by_file.setdefault(e["file"], []).append(e)
        depth = min(int(self.settings.get("follow_depth", 6)), 3)
        most = int(self.settings.get("attach_calls_max", 200))      # call lines followed per name (common names)
        fn_values: dict[tuple[str, str], list[str]] = {}
        for t in self.m.of_type("value"):
            if t.get("found") == "read" and t.get("unit"):
                u = self.m.things[t["unit"]]
                parts = u["name"].split(".")
                name = parts[-2] if parts[-1] == "__init__" and len(parts) > 1 else parts[-1]
                fn_values.setdefault((u["at"].split(":")[0], name), []).append(t["id"])
        tpls = templates.of(self.src)
        for (file, name), vids in fn_values.items():
            reached: set[str] = set()
            shown: list[str] = []
            todo, seen = [(name, file)], set()
            for _ in range(depth):
                nxt = []
                for nm, near in todo:
                    if (nm, near) in seen:
                        continue
                    seen.add((nm, near))
                    for tpl, ln in (tpls.refs(nm) if tpls is not None and len(nm) > 3 else []):
                        reached |= tpls.entries(tpl)        # read in a template: shown by the entries that render it
                        shown.append(at(tpl, ln))
                    for rel, i in self._call_lines(near).get(nm, ())[:most]:
                        if re.match(rf"\s*(?:async\s+)?(?:def|function)\s+{re.escape(nm)}\b", self.src.lines(rel)[i]):
                            continue
                        n = i + 1
                        e = self._entry_at(by_file.get(rel) or [], rel, n)
                        if e is not None:
                            reached.add(entry_id(self.m, e))
                            continue
                        caller, start = self.src.enclosing(rel, n)
                        if caller and caller != nm:
                            nxt.append((caller, rel))
                todo = nxt
            for eid in reached:
                if eid in self.m.things:
                    logic = self.m.things[eid]["logic"]
                    logic.extend(v for v in vids if v not in logic)
            if shown:
                for v in vids:
                    self.m.things[v]["shown_in"] = list(dict.fromkeys(shown))[: int(self.settings.get("shown_in_max", 12))]

    def _call_lines(self, near: str) -> dict[str, list[tuple[str, int]]]:
        """name -> (file, line index) of each call of it (`name(`, and `.name` in Python) in the code files of the
        language of `near`: read once per language, not once per name (a large repository has thousands of files)."""
        py = near.endswith(".py")
        key = os.path.splitext(near)[1] if not py else ".py"
        ix = self.__dict__.setdefault("_calls_ix", {})
        if key not in ix:
            got: dict[str, list[tuple[str, int]]] = {}
            rx = re.compile(r"(?<![\w$])([A-Za-z_$][\w$]*)\s*\(" + (r"|\.([A-Za-z_]\w*)\b" if py else ""))
            for rel in self.src.code_files(near):
                if is_test_path(rel):
                    continue
                for i, line in enumerate(self.src.lines(rel)):
                    for mm in rx.finditer(line):
                        lst = got.setdefault(mm.group(1) or mm.group(2), [])
                        if not lst or lst[-1] != (rel, i):
                            lst.append((rel, i))
            ix[key] = got
        return ix[key]

    def _entry_at(self, es: list[dict], rel: str, n: int) -> dict | None:
        """The entry point whose handler holds line n: the nearest entry above it with no other function in between."""
        best = None
        for e in es:
            if e["line"] <= n and (best is None or e["line"] > best["line"]):
                best = e
        if best is None:
            return None
        caller, start = self.src.enclosing(rel, n)
        if start and start > best["line"]:
            sym = (best.get("symbol") or "").split(".")[-1]
            return best if caller == sym else None
        return best


def _accessor(f: Func) -> bool:
    """A getter: the body only returns a field or a name (`return this.price;`, `return self._total`)."""
    body = f.node.child_by_field_name("body") if f.node is not None else None
    if body is None:
        return False
    return bool(re.fullmatch(r"\{?\s*(?:return\s+)?(?:this\.|self\.)?[\w$]+\s*;?\s*\}?", text(body, f.src).strip()))


def run(m: Map, inv: dict, src: Source, settings: dict, runner=None, answers=None, log=print, select=None) -> dict:
    """`select`: only the values reached from these entry points or stores, or whose function or file name matches
    (for a map of several repositories, where every value would cost too much)."""
    lad = Ladder(m, inv, src, settings, runner, answers, log, select=list(select or []))
    lad.index()
    lad.collect()
    log(f"  {sum(1 for _, h in lad.values if not h)} values, {sum(1 for _, h in lad.values if h)} helper values, "
        f"{len({lad._fkey(v.func) for v, _ in lad.values})} functions")
    if runner is not None:
        lad.reduce("sonnet")
        lad.check()
        if settings.get("retry", True):
            lad.retry()
    else:
        lad._todo_by_func()
    shares = lad.to_map()
    if answers is not None:
        answers.save()
    return {**shares, **lad.stats, "cost_usd": round(lad.stats["cost_usd"], 4)}
